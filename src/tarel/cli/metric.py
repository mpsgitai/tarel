"""`tarel metric`: describe existing measures as scoped metrics; nothing is computed."""

from __future__ import annotations

import argparse
from typing import Any

from tarel.cli._args import add_format_argument
from tarel.cli._output import print_json
from tarel.metric_semantics import ADDITIVITY, AGGREGATIONS
from tarel.metrics.application import (
    check_metrics_use_case,
    list_metric_candidates_use_case,
    list_metrics_use_case,
    pin_metric_use_case,
    review_metric_use_case,
    show_metric_use_case,
    unpin_metric_use_case,
)
from tarel.metrics.contracts import AUTHORITIES, METRIC_STATES


def register(subcommands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    metric = subcommands.add_parser(
        "metric",
        help="Describe existing measures as scoped metrics with aggregation guardrails.",
        description=(
            "Scoped metrics are metadata over measures that already exist in a source system. "
            "They say where a meaning holds (workspace, system or zone) and how the measure "
            "may be aggregated. TAREL never computes them."
        ),
    )
    commands = metric.add_subparsers(dest="metric_command", required=True)

    pin = commands.add_parser("pin", help="Describe one existing measure as a scoped metric.")
    _scope_arguments(pin)
    pin.add_argument(
        "--object", required=True, dest="object_ref",
        help="Table or view as GRAPH:NAMESPACE.OBJECT.",
    )
    pin.add_argument(
        "--field", action="append", required=True, dest="fields",
        help="Measure field on that object; repeat for ratios and composite measures.",
    )
    pin.add_argument("--name", required=True, help="Business name, e.g. 'Net revenue'.")
    pin.add_argument("--agg", required=True, choices=AGGREGATIONS, help="Default aggregation.")
    pin.add_argument(
        "--additivity", required=True, choices=ADDITIVITY,
        help="Whether the measure may be summed across all dimensions, all but time, or none.",
    )
    pin.add_argument("--time-agg", choices=AGGREGATIONS, help="Aggregation across time.")
    pin.add_argument("--time-field", help="Snapshot or date field (required for semi_additive).")
    pin.add_argument("--currency-field", help="Field that holds the currency of the amount.")
    pin.add_argument("--weight-field", help="Weight field (required for WEIGHTED_AVG).")
    pin.add_argument("--unit", help="Unit such as EUR, %%, FTE or units.")
    pin.add_argument("--ratio-hint", help="How the source computes a ratio; text only, not run.")
    pin.add_argument("--sign-convention", help="How signs are stored, e.g. credits positive.")
    pin.add_argument(
        "--authority", choices=AUTHORITIES, default="operational",
        help="Standing of this definition among others of the same concept.",
    )
    pin.add_argument("--grain", help="Grain of the measure when it differs from the object's.")
    pin.add_argument("--description", default="")
    pin.add_argument(
        "--synonym", action="append", default=[], dest="synonyms",
        help="Other business name that refers to this metric; repeatable.",
    )
    pin.add_argument(
        "--caveat", action="append", default=[], dest="caveats",
        help="Known limitation shown as a guardrail; repeatable.",
    )
    pin.add_argument(
        "--fanout-warning", action="append", default=[], dest="fanout_warnings",
        help="Join that multiplies rows of this measure; repeatable.",
    )
    pin.add_argument("--concept", help="Concept key shared across scopes (default: from --name).")
    pin.add_argument("--id", dest="metric_id", help="Metric ID (default: from scope and name).")
    pin.add_argument("--state", choices=("draft", "validated"), default="draft")
    pin.add_argument("--replace", action="store_true", help="Replace a metric with the same ID.")
    pin.add_argument("--expected-revision", help="Fail unless the workspace metrics are at it.")
    add_format_argument(pin)

    listing = commands.add_parser("list", help="List the scoped metrics of a workspace.")
    _scope_arguments(listing)
    listing.add_argument("--concept", help="Only this concept key.")
    listing.add_argument("--authority", choices=AUTHORITIES, help="Only metrics of this authority.")
    listing.add_argument("--state", action="append", choices=METRIC_STATES, dest="states")
    add_format_argument(listing, pretty=True)

    show = commands.add_parser(
        "show", help="Every metric a term names, with guardrails; never picks one for you."
    )
    show.add_argument("term", help="Metric ID, concept key, name or synonym.")
    _scope_arguments(show)
    add_format_argument(show, pretty=True)

    candidates = commands.add_parser(
        "candidates", help="Fields annotated as measures that no metric describes yet."
    )
    _scope_arguments(candidates)
    candidates.add_argument("--limit", type=int, default=20)
    add_format_argument(candidates, pretty=True)

    check = commands.add_parser(
        "check", help="Check metrics against current graphs and zones; exit 1 on errors."
    )
    check.add_argument("--workspace", required=True, metavar="NAME")
    add_format_argument(check, pretty=True)

    review = commands.add_parser("review", help="Record one human approve or reject decision.")
    review.add_argument("metric_id", help="ID of the metric to review.")
    review.add_argument("--workspace", required=True, metavar="NAME")
    review.add_argument("--decision", required=True, choices=("approve", "reject"))
    review.add_argument("--reason", required=True)
    review.add_argument("--revision", required=True, help="Workspace metrics revision you saw.")
    add_format_argument(review)

    unpin = commands.add_parser("unpin", help="Remove one scoped metric.")
    unpin.add_argument("metric_id", help="ID of the metric to remove.")
    unpin.add_argument("--workspace", required=True, metavar="NAME")
    unpin.add_argument("--expected-revision")
    add_format_argument(unpin)


def dispatch(args: argparse.Namespace) -> int | None:
    if args.command != "metric":
        return None
    command = args.metric_command
    if command == "pin":
        result: Any = pin_metric_use_case(
            args.workspace,
            name=args.name,
            object_ref=args.object_ref,
            fields=tuple(args.fields),
            default_aggregation=args.agg,
            additivity=args.additivity,
            system=args.system,
            zone=args.zone,
            time_aggregation=args.time_agg,
            time_field=args.time_field,
            currency_field=args.currency_field,
            weight_field=args.weight_field,
            unit=args.unit,
            ratio_hint=args.ratio_hint,
            sign_convention=args.sign_convention,
            authority=args.authority,
            grain=args.grain,
            description=args.description,
            synonyms=tuple(args.synonyms),
            caveats=tuple(args.caveats),
            fanout_warnings=tuple(args.fanout_warnings),
            concept_key=args.concept,
            metric_id=args.metric_id,
            state=args.state,
            replace_existing=args.replace,
            expected_revision=args.expected_revision,
        )
    elif command == "list":
        result = list_metrics_use_case(
            args.workspace,
            system=args.system,
            zone=args.zone,
            concept_key=args.concept,
            authority=args.authority,
            states=frozenset(args.states) if args.states else None,
        )
    elif command == "show":
        result = show_metric_use_case(
            args.workspace, args.term, system=args.system, zone=args.zone
        )
    elif command == "candidates":
        result = list_metric_candidates_use_case(
            args.workspace, system=args.system, zone=args.zone, limit=args.limit
        )
    elif command == "check":
        result = check_metrics_use_case(args.workspace)
    elif command == "review":
        result = review_metric_use_case(
            args.workspace,
            args.metric_id,
            decision=args.decision,
            reason=args.reason,
            expected_revision=args.revision,
        )
    else:
        result = unpin_metric_use_case(
            args.workspace, args.metric_id, expected_revision=args.expected_revision
        )
    payload = result.to_dict()
    if args.format == "json":
        print_json(payload, ensure_ascii=False)
    elif args.format == "pretty":
        from tarel.cli._pretty_metrics import render_metric_pretty

        render_metric_pretty(command, payload)
    else:
        _render_text(command, payload)
    if command == "check" and payload["outcome"] == "errors":
        return 1
    return 0


def _scope_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", required=True, metavar="NAME")
    parser.add_argument("--system", help="Limit to one system of the workspace.")
    parser.add_argument(
        "--zone", help="Limit to one zone; needs --system when the zone name is not unique."
    )


def _render_text(command: str, payload: dict[str, Any]) -> None:
    workspace = payload["workspace"]
    if command == "list":
        if not payload["metrics"]:
            print(f"Metrics for {workspace}: none defined")
            return
        for metric in payload["metrics"]:
            print("\t".join(_metric_cells(metric)))
    elif command == "show":
        matches = payload["matches"]
        if not matches:
            print(f"No metric in {workspace} matches {payload['term']!r}")
            return
        if payload["ambiguous"]:
            scopes = len({scope_label(item["metric"]["scope"]) for item in matches})
            print(
                f"{payload['term']!r} has {len(matches)} definitions in {scopes} scopes; "
                "choose one with --system/--zone."
            )
        for item in matches:
            _print_match(item)
    elif command == "candidates":
        if not payload["candidates"]:
            print(f"Measure candidates in {workspace}: none")
            return
        for item in payload["candidates"]:
            print(f"{item['graph']}:{item['object']}\t{item['field']}\t{item['annotation_state']}")
        if payload["omitted"]:
            print(f"... {payload['omitted']} more (raise --limit)")
    elif command == "check":
        counts = payload["counts"]
        print(
            f"Metric check for {workspace}: {payload['outcome']} "
            f"({counts['metrics']} metrics, {counts['errors']} errors, "
            f"{counts['warnings']} warnings, {counts['drafts']} drafts)"
        )
        for item in payload["diagnostics"]:
            print(f"{item['severity']}\t{item['code']}\t{item['metric_id']}\t{item['message']}")
    elif "removed" in payload:
        print(f"Removed {payload['removed']} from {workspace}\trevision {payload['revision']}")
    else:
        metric = payload["metric"]
        verb = "Reviewed" if command == "review" else "Pinned"
        print(
            f"{verb} {metric['id']} ({metric['state']}) in {scope_label(metric['scope'])}"
            f"\trevision {payload['revision']}"
        )


def _print_match(item: dict[str, Any]) -> None:
    metric = item["metric"]
    rule = metric["aggregation"]
    print("\t".join(_metric_cells(metric)))
    aggregation = rule["default_aggregation"]
    if rule["time_aggregation"]:
        aggregation += f", {rule['time_aggregation']} over time"
    unit = f" in {rule['unit']}" if rule["unit"] else ""
    print(f"  aggregation: {aggregation} ({rule['additivity']}){unit}")
    if item["effective_grain"]:
        print(f"  grain: {item['effective_grain']} (from {item['grain_source']})")
    if metric["description"]:
        print(f"  description: {metric['description']}")
    for line in item["guardrails"]:
        print(f"  - {line}")


def _metric_cells(metric: dict[str, Any]) -> list[str]:
    binding = metric["binding"]
    return [
        metric["id"],
        metric["name"],
        scope_label(metric["scope"]),
        metric["concept_key"],
        metric["authority"],
        metric["state"],
        f"{binding['graph']}:{binding['object']}.{','.join(binding['fields'])}",
    ]


def scope_label(scope: dict[str, Any]) -> str:
    if scope["kind"] == "zone":
        return f"zone {scope['system']}:{scope['zone']}"
    if scope["kind"] == "system":
        return f"system {scope['system']}"
    return "workspace"
