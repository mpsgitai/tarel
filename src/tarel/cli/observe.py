"""`tarel observe`: integrated 4-axis observation (Coverage, Liveness, Shape, Conservation)."""

from __future__ import annotations

import argparse
from pathlib import Path

from tarel.cli._args import Subcommands, add_format_argument, add_scope_arguments
from tarel.cli._output import print_json
from tarel.connectors.observe_contracts import TIME_ENCODINGS
from tarel.observe.contracts import (
    OBSERVE_LEVELS,
    VALID_CADENCES,
    ObserveCoverageResult,
    ObserveDigestResult,
    ObserveError,
    ObserveRunResult,
)


def register(subcommands: Subcommands) -> None:
    """Register the `observe` command group."""
    observe = subcommands.add_parser(
        "observe",
        help="Run aggregate-only observations, inspect coverage honesty, and compress digests.",
    )
    actions = observe.add_subparsers(dest="observe_action")

    run_p = actions.add_parser(
        "run",
        help="Run Stage 1 metadata pulse and change-gated Stage 2/3 sketches.",
    )
    _add_target_args(run_p)
    run_p.add_argument("--lookback-days", type=int, default=7, help="Recent window size in days.")
    run_p.add_argument("--as-of", help="Replay or anchor observation date (YYYY-MM-DD).")
    run_p.add_argument(
        "--max-level",
        choices=OBSERVE_LEVELS,
        help="Clamp observation intensity for this run.",
    )
    run_p.add_argument(
        "--force-stage2",
        action="store_true",
        help="Bypass version-token change gate and refresh Stage 2 sketches.",
    )
    run_p.add_argument(
        "--include-draft-observe",
        action="store_true",
        help="Allow unvalidated draft annotation intensity levels above watch.",
    )
    add_format_argument(run_p, default="text")

    digest_p = actions.add_parser(
        "digest",
        help="Render the compressed 4-axis digest (Coverage, Findings, Pulse).",
    )
    _add_target_args(digest_p)
    digest_p.add_argument("--as-of", help="Evaluation date (YYYY-MM-DD).")
    digest_p.add_argument(
        "--include-notable",
        action="store_true",
        help="Include below-threshold notable movements.",
    )
    digest_p.add_argument(
        "--compact",
        action="store_true",
        help="Return token-bounded digest (full findings & coverage, bounded pulse).",
    )
    digest_p.add_argument(
        "--max-entries",
        type=int,
        help="Maximum pulse entries to include in the response.",
    )
    digest_p.add_argument(
        "--status",
        dest="status_filter",
        choices=("observed", "degraded", "blind", "anomalous", "active", "static", "empty"),
        help="Filter returned pulse entries by state or coverage status.",
    )
    digest_p.add_argument(
        "--min-observed-pct",
        type=float,
        metavar="PCT",
        help=(
            "Exit 1 when fewer than PCT percent of in-scope objects are observed "
            "(default: exit 1 only when nothing in scope is observed)."
        ),
    )
    digest_p.add_argument(
        "--format",
        choices=("text", "brief", "json"),
        default="brief",
        help="Output format (default: brief).",
    )

    cov_p = actions.add_parser(
        "coverage",
        help="Inspect Coverage Ledger (observed/degraded/blind with typed reasons).",
    )
    _add_target_args(cov_p)
    cov_p.add_argument(
        "--compact",
        action="store_true",
        help="Prioritize observed/degraded entries and cap returned rows (default 100).",
    )
    cov_p.add_argument(
        "--max-entries",
        type=int,
        help="Maximum coverage entries to include in the response.",
    )
    cov_p.add_argument(
        "--status",
        dest="status_filter",
        choices=("observed", "degraded", "blind"),
        help="Filter returned coverage entries by status.",
    )
    add_format_argument(cov_p, default="text")

    ign_p = actions.add_parser(
        "ignore",
        help="Record an explained date window to suppress active alerts and clean baselines.",
    )
    ign_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    ign_p.add_argument(
        "--object",
        action="append",
        dest="objects",
        required=True,
        help="Object id to ignore; repeat for multiple objects.",
    )
    ign_p.add_argument("--date", required=True, help="Bucket date to ignore (YYYY-MM-DD).")
    ign_p.add_argument("--reason", required=True, help="Human-readable explanation.")
    ign_p.add_argument("--metric", help="Optional single metric to ignore (default: all).")
    add_format_argument(ign_p, default="text")

    igns_p = actions.add_parser(
        "ignores",
        help="List recorded ignored date windows.",
    )
    igns_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    igns_p.add_argument("--object", dest="object_id", help="Filter by object id.")
    igns_p.add_argument("--date", help="Filter by bucket date (YYYY-MM-DD).")
    add_format_argument(igns_p, default="text")

    unign_p = actions.add_parser(
        "unignore",
        help="Remove recorded ignored date window(s) so findings surface again.",
    )
    unign_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    unign_p.add_argument("--id", dest="ignore_id", type=int, help="Specific ignore row id.")
    unign_p.add_argument("--object", dest="object_id", help="Object id to unignore.")
    unign_p.add_argument("--date", help="Optional bucket date filter (YYYY-MM-DD).")
    unign_p.add_argument("--metric", help="Optional metric filter.")
    add_format_argument(unign_p, default="text")

    pol_p = actions.add_parser(
        "policy",
        help="Inspect or update annotation-driven observation policy on a graph object.",
    )
    pol_p.add_argument("graph", help="Target graph name.")
    pol_p.add_argument("object_id", help="Exact object node id.")
    pol_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    pol_p.add_argument("--level", choices=OBSERVE_LEVELS, help="Observation intensity level.")
    pol_p.add_argument("--cadence", choices=sorted(VALID_CADENCES), help="Expected update cadence.")
    pol_p.add_argument("--time-field", help="Explicit semantic time field name.")
    pol_p.add_argument(
        "--time-encoding",
        choices=sorted(TIME_ENCODINGS),
        help="Explicit semantic time encoding; month encodings bucket on the month start.",
    )
    pol_p.add_argument(
        "--min-cohort-size", type=int, help="Minimum k-cohort size for quantiles/TVD."
    )
    pol_p.add_argument(
        "--draft",
        action="store_true",
        help="Leave annotation in draft state instead of marking validated.",
    )
    add_format_argument(pol_p, default="text")

    src_p = actions.add_parser(
        "source",
        help="Set source-wide observation defaults and the per-source cost budget.",
    )
    src_p.add_argument("source", help="Logical source name.")
    src_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    src_p.add_argument(
        "--default-level", choices=OBSERVE_LEVELS, help="Level for objects without an override."
    )
    src_p.add_argument(
        "--max-level", choices=OBSERVE_LEVELS, help="Clamp every object of this source."
    )
    src_p.add_argument("--cadence", choices=sorted(VALID_CADENCES), help="Default cadence.")
    src_p.add_argument(
        "--min-cohort-size", type=int, help="Default minimum k-cohort size for quantiles/TVD."
    )
    src_p.add_argument("--max-query-seconds", type=float, help="Budget: one source query.")
    src_p.add_argument("--max-source-seconds", type=float, help="Budget: whole source per run.")
    src_p.add_argument(
        "--max-stage2-objects", type=int, help="Budget: Stage 2 window objects per run."
    )
    src_p.add_argument("--max-columns", type=int, help="Budget: sketched columns per object.")
    src_p.add_argument(
        "--max-file-bytes", type=int, help="Budget: largest file the files connector streams."
    )
    src_p.add_argument(
        "--clear",
        action="store_true",
        help="Drop the stored source policy before applying the given values.",
    )
    add_format_argument(src_p, default="text")

    con_p = actions.add_parser(
        "conserve",
        help="Attach a cross-layer Measure Conservation rule to a downstream object.",
    )
    con_p.add_argument("graph", help="Downstream graph name.")
    con_p.add_argument("downstream_object_id", help="Downstream object node id.")
    con_p.add_argument("--upstream", required=True, help="Upstream object node id.")
    con_p.add_argument("--upstream-field", required=True, help="Upstream additive measure column.")
    con_p.add_argument(
        "--downstream-field", required=True, help="Downstream aggregated measure column."
    )
    con_p.add_argument(
        "--grain", choices=("total", "month", "day"), default="total", help="Alignment grain."
    )
    con_p.add_argument(
        "--mode", choices=("exact", "bounded_subset"), default="exact", help="Conservation mode."
    )
    con_p.add_argument("--tolerance", type=float, default=0.001, help="Relative ratio tolerance.")
    con_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    add_format_argument(con_p, default="text")

    uncon_p = actions.add_parser(
        "unconserve",
        help="Remove cross-layer Measure Conservation rule(s) from a downstream object.",
    )
    uncon_p.add_argument("graph", help="Downstream graph name.")
    uncon_p.add_argument("downstream_object_id", help="Downstream object node id.")
    uncon_p.add_argument("--upstream", help="Filter by upstream object node id.")
    uncon_p.add_argument("--upstream-field", help="Filter by upstream measure column.")
    uncon_p.add_argument("--downstream-field", help="Filter by downstream measure column.")
    uncon_p.add_argument(
        "--all", dest="remove_all", action="store_true", help="Remove all conservation rules."
    )
    uncon_p.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    add_format_argument(uncon_p, default="text")


def dispatch(args: argparse.Namespace) -> int | None:
    """Dispatch `tarel observe ...` to application use cases."""
    if args.command != "observe":
        return None
    from tarel.observe.application import (
        observe_add_conservation_use_case,
        observe_coverage_use_case,
        observe_digest_use_case,
        observe_get_policy_use_case,
        observe_ignore_use_case,
        observe_list_ignores_use_case,
        observe_remove_conservation_use_case,
        observe_run_use_case,
        observe_set_policy_use_case,
        observe_set_source_policy_use_case,
        observe_unignore_use_case,
    )
    from tarel.runtime import TarelRuntime

    state_root = getattr(args, "state_root", None)
    runtime = TarelRuntime.local(state_root) if state_root is not None else None
    action = getattr(args, "observe_action", None)

    if action == "run":
        result = observe_run_use_case(
            graphs=tuple(args.graphs or ()),
            workspace=args.workspace,
            systems=tuple(args.systems or ()),
            areas=tuple(args.areas or ()),
            zones=tuple(args.zones or ()),
            lookback_days=args.lookback_days,
            as_of=args.as_of,
            max_level=args.max_level,
            force_stage2=bool(args.force_stage2),
            include_draft_observe=bool(args.include_draft_observe),
            runtime=runtime,
        )
        if args.format == "json":
            print_json(result.to_dict())
        else:
            print(_format_run(result))
        return 0

    if action == "digest":
        pct = args.min_observed_pct
        if pct is not None and not 0.0 <= pct <= 100.0:
            raise ObserveError(
                "invalid_min_observed_pct", "--min-observed-pct must be between 0 and 100."
            )
        digest = observe_digest_use_case(
            graphs=tuple(args.graphs or ()),
            workspace=args.workspace,
            systems=tuple(args.systems or ()),
            areas=tuple(args.areas or ()),
            zones=tuple(args.zones or ()),
            as_of=args.as_of,
            include_notable=bool(args.include_notable),
            compact=bool(args.compact),
            max_entries=args.max_entries,
            status_filter=args.status_filter,
            runtime=runtime,
        )
        if args.format == "json":
            print_json(digest.to_dict())
        else:
            print(_format_digest(digest))
        return _digest_exit_status(digest, args.min_observed_pct)

    if action == "coverage":
        cov = observe_coverage_use_case(
            graphs=tuple(args.graphs or ()),
            workspace=args.workspace,
            systems=tuple(args.systems or ()),
            areas=tuple(args.areas or ()),
            zones=tuple(args.zones or ()),
            compact=bool(args.compact),
            max_entries=args.max_entries,
            status_filter=args.status_filter,
            runtime=runtime,
        )
        if args.format == "json":
            print_json(cov.to_dict())
        else:
            print(_format_coverage(cov))
        return 0

    if action == "ignore":
        ign = observe_ignore_use_case(
            object_ids=tuple(args.objects or ()),
            bucket_date=args.date,
            reason=args.reason,
            metric=args.metric,
            runtime=runtime,
        )
        if args.format == "json":
            print_json(ign.to_dict())
        else:
            print(f"Ignored {ign.recorded} window(s) for {ign.bucket_date}: {ign.reason}")
        return 0

    if action == "ignores":
        items = observe_list_ignores_use_case(
            object_id=args.object_id,
            bucket_date=args.date,
            runtime=runtime,
        )
        if args.format == "json":
            print_json({"ignores": [item.to_dict() for item in items], "status": "ok"})
        elif not items:
            print("No ignored windows recorded.")
        else:
            for item in items:
                m = f" metric={item.metric}" if item.metric else ""
                print(
                    f"  #{item.id} {item.bucket_date} {item.object_id}{m} — {item.reason}"
                )
        return 0

    if action == "unignore":
        removed = observe_unignore_use_case(
            object_id=args.object_id,
            bucket_date=args.date,
            metric=args.metric,
            ignore_id=args.ignore_id,
            runtime=runtime,
        )
        if args.format == "json":
            print_json(removed)
        else:
            print(f"Removed {removed['removed']} ignored window(s).")
        return 0

    if action == "policy":
        has_mutation = any(
            v is not None
            for v in (
                args.level,
                args.cadence,
                args.time_field,
                args.time_encoding,
                args.min_cohort_size,
            )
        )
        if not has_mutation:
            current = observe_get_policy_use_case(
                graph=args.graph,
                object_id=args.object_id,
                runtime=runtime,
            )
            if args.format == "json":
                print_json(current)
            else:
                resolved = current.get("resolved")
                eff = (
                    resolved.get("effective_level")
                    if isinstance(resolved, dict)
                    else "unmapped"
                )
                print(
                    f"Observe policy on {args.object_id} (effective={eff}, "
                    f"state={current['annotation_state']}): {current['observe']}"
                )
            return 0
        updated = observe_set_policy_use_case(
            graph=args.graph,
            object_id=args.object_id,
            level=args.level,
            cadence=args.cadence,
            time_field=args.time_field,
            time_encoding=args.time_encoding,
            min_cohort_size=args.min_cohort_size,
            validate=not bool(args.draft),
            runtime=runtime,
        )
        if args.format == "json":
            print_json(updated)
        else:
            print(
                f"Updated observe policy on {args.object_id} ({updated['state']}): "
                f"{updated['observe']}"
            )
        return 0

    if action == "source":
        budget = {
            key: value
            for key, value in (
                ("max_query_seconds", args.max_query_seconds),
                ("max_source_seconds", args.max_source_seconds),
                ("max_stage2_objects", args.max_stage2_objects),
                ("max_columns", args.max_columns),
                ("max_file_bytes", args.max_file_bytes),
            )
            if value is not None
        }
        changed = observe_set_source_policy_use_case(
            source=args.source,
            default_level=args.default_level,
            max_level=args.max_level,
            cadence=args.cadence,
            min_cohort_size=args.min_cohort_size,
            budget=budget or None,
            clear=bool(args.clear),
            runtime=runtime,
        )
        if args.format == "json":
            print_json(changed)
        else:
            print(f"Updated observe policy on source {args.source}: {changed['observe']}")
        return 0

    if action == "conserve":
        added = observe_add_conservation_use_case(
            graph=args.graph,
            downstream_object_id=args.downstream_object_id,
            upstream_object_id=args.upstream,
            upstream_field=args.upstream_field,
            downstream_field=args.downstream_field,
            grain=args.grain,
            mode=args.mode,
            tolerance=args.tolerance,
            runtime=runtime,
        )
        if args.format == "json":
            print_json(added)
        else:
            print(
                f"Added conservation rule on {args.downstream_object_id}: "
                f"{args.upstream}.{args.upstream_field} -> {args.downstream_field} "
                f"({args.mode}, grain={args.grain}, tol={args.tolerance})"
            )
        return 0

    if action == "unconserve":
        removed = observe_remove_conservation_use_case(
            graph=args.graph,
            downstream_object_id=args.downstream_object_id,
            upstream_object_id=args.upstream,
            upstream_field=args.upstream_field,
            downstream_field=args.downstream_field,
            remove_all=bool(args.remove_all),
            runtime=runtime,
        )
        if args.format == "json":
            print_json(removed)
        else:
            print(
                f"Removed {removed['removed']} conservation rule(s) from "
                f"{args.downstream_object_id}."
            )
        return 0

    return None


def _digest_exit_status(digest: ObserveDigestResult, min_observed_pct: float | None) -> int:
    """6 = active findings; 1 = coverage too thin to call the scope clean; 0 = clean.

    A scope where nothing is observed has no findings by construction, so it must not exit 0.
    """
    if digest.anomalies:
        return 6
    cov = digest.coverage
    if cov.observed + cov.degraded == 0:
        return 1
    if min_observed_pct is not None:
        observed_pct = 100.0 * cov.observed / cov.total if cov.total else 0.0
        if observed_pct < min_observed_pct:
            return 1
    return 0


def _add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-root",
        type=Path,
        help="Explicit private TAREL state root; defaults to .tarel in the current directory.",
    )
    parser.add_argument("--workspace", help="Observe a workspace across one or more graphs.")
    add_scope_arguments(parser)


def _format_run(res: ObserveRunResult) -> str:
    cov = res.coverage
    lines = [
        f"TAREL OBSERVE RUN · {res.run_id} · as_of={res.as_of} "
        f"(wall: {res.cost.duration_ms:.0f}ms · s1={res.cost.stage1_objects} "
        f"s2={res.cost.stage2_objects} skipped={res.cost.stage2_skipped_unchanged} "
        f"s3={res.cost.stage3_checks})",
        _format_ledger_block(cov),
        f"Observations written: {res.observations_written} · "
        f"sidecars: {', '.join(res.sidecars_written)}",
    ]
    return "\n".join(lines)


def _format_digest(digest: ObserveDigestResult) -> str:
    cost_str = ""
    if digest.cost is not None:
        cost_str = (
            f" (wall: {digest.cost.duration_ms:.0f}ms · s1={digest.cost.stage1_objects} "
            f"s2={digest.cost.stage2_objects} skipped={digest.cost.stage2_skipped_unchanged})"
        )
    raw_graphs = digest.scope.get("graphs")
    graph_list = raw_graphs if isinstance(raw_graphs, list) else []
    scope_label = (
        f"workspace={digest.scope['workspace']}"
        if "workspace" in digest.scope
        else f"graphs={','.join(str(g) for g in graph_list)}"
    )
    suppressed_note = (
        f" · {digest.suppressed_findings} suppressed"
        if digest.suppressed_findings > 0
        else ""
    )
    lines = [
        f"TAREL OBSERVE DIGEST · {scope_label} · as_of={digest.as_of}{cost_str}",
        "",
        _format_ledger_block(digest.coverage),
        "",
        f"FINDINGS ({len(digest.anomalies)} active{suppressed_note})",
    ]
    if not digest.anomalies and digest.coverage.observed + digest.coverage.degraded == 0:
        lines.append("  None found, but nothing in scope is observed: this is not a clean result.")
    elif not digest.anomalies:
        lines.append("  None.")
    else:
        for idx, item in enumerate(digest.anomalies, 1):
            lines.append(
                f"  {idx}. [{item.severity.upper()} · {item.category.upper()}] {item.object_id}"
            )
            lines.append(f"     {item.summary} [origin: {item.origin}]")
            if item.downstream_affected:
                lines.append(f"     downstream_affected: {', '.join(item.downstream_affected)}")
            if item.schema_change_report:
                lines.append(f"     schema_change_report: {item.schema_change_report}")

    counts = digest.pulse_counts or {
        "active": sum(1 for p in digest.pulse if p.state == "active"),
        "static": sum(1 for p in digest.pulse if p.state == "static"),
        "empty": sum(1 for p in digest.pulse if p.state == "empty"),
        "anomalous": sum(1 for p in digest.pulse if p.state == "anomalous"),
        "blind": sum(1 for p in digest.pulse if p.state == "blind"),
    }
    lines.extend(
        [
            "",
            "LIVENESS PULSE",
            f"  active: {counts['active']} · static: {counts['static']} · "
            f"empty: {counts['empty']} · anomalous: {counts['anomalous']} · "
            f"blind: {counts['blind']}",
        ]
    )
    return "\n".join(lines)


def _format_coverage(cov: ObserveCoverageResult) -> str:
    lines = [_format_ledger_block(cov.coverage), ""]
    for entry in cov.entries:
        reason = f" ({entry.reason})" if entry.reason else ""
        axis = f" axis={entry.time_axis}:{entry.time_encoding}" if entry.time_axis else ""
        skip = " [unchanged->s2_skipped]" if entry.stage2_skipped else ""
        lines.append(
            f"  [{entry.status.upper():8s} {entry.depth:3s}] {entry.graph}/{entry.label} "
            f"via {entry.connector}{reason}{axis}{skip}"
        )
    return "\n".join(lines)


def _format_ledger_block(cov: object) -> str:
    # Accept CoverageLedger cleanly
    from tarel.observe.contracts import CoverageLedger

    assert isinstance(cov, CoverageLedger)
    obs_pct = round(100.0 * cov.observed / cov.total, 1) if cov.total else 0.0
    deg_pct = round(100.0 * cov.degraded / cov.total, 1) if cov.total else 0.0
    bld_pct = round(100.0 * cov.blind / cov.total, 1) if cov.total else 0.0
    depths = " · ".join(f"{k}: {v}" for k, v in sorted(cov.by_depth.items())) or "none"
    deg_r = " · ".join(f"{k}: {v}" for k, v in sorted(cov.degraded_reasons.items())) or "none"
    bld_r = " · ".join(f"{k}: {v}" for k, v in sorted(cov.blind_reasons.items())) or "none"
    return "\n".join(
        [
            f"COVERAGE LEDGER ({cov.total} objects)",
            f"  Observed  {cov.observed:3d} ({obs_pct:5.1f}%)  [{depths}]",
            f"  Degraded  {cov.degraded:3d} ({deg_pct:5.1f}%)  [{deg_r}]",
            f"  Blind     {cov.blind:3d} ({bld_pct:5.1f}%)  [{bld_r}]",
        ]
    )
