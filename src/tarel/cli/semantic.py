"""Thin CLI adapter for semantic-model imports and Semantic Bridge workflows."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from tarel.cli._args import add_format_argument
from tarel.cli._output import print_json
from tarel.cli._text_semantic import (
    apply_lines,
    compare_lines,
    export_lines,
    run_lines,
    show_lines,
)
from tarel.semantics.application import (
    bind_semantic_import_use_case,
    edit_semantic_source_use_case,
    import_semantic_use_case,
    list_semantic_imports_use_case,
    load_semantic_import_use_case,
    plan_semantic_refresh_use_case,
    read_semantic_patch,
    review_semantic_target_use_case,
    semantic_formats_use_case,
)
from tarel.semantics.bridge_application import (
    apply_semantic_writeback_use_case,
    compare_semantic_use_case,
    export_semantic_use_case,
    impact_semantic_use_case,
    propose_semantic_writeback_use_case,
    run_semantic_bridge_use_case,
)
from tarel.semantics.export import EXPORT_FORMATS


def register(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    semantic = subcommands.add_parser(
        "semantic",
        help="Import, bind, review, compare, export, and trace external semantic-layer models.",
    )
    commands = semantic.add_subparsers(dest="semantic_command")

    formats_cmd = commands.add_parser("formats", help="List supported semantic formats.")
    add_format_argument(formats_cmd)

    import_command = commands.add_parser(
        "import",
        help="Import a semantic model (optionally bound to one TAREL graph).",
    )
    import_command.add_argument("name")
    import_command.add_argument("--graph", default=None)
    import_command.add_argument("--source", required=True, type=Path)
    import_command.add_argument(
        "--source-format",
        dest="semantic_format",
        default="ossie",
    )
    import_command.add_argument("--replace", action="store_true")
    add_format_argument(import_command)

    list_command = commands.add_parser("list", help="List saved semantic imports.")
    list_command.add_argument("--graph")
    add_format_argument(list_command)

    show = commands.add_parser("show", help="Show one normalized semantic import.")
    show.add_argument("name")
    show.add_argument("--include-source", action="store_true")
    add_format_argument(show)

    bind = commands.add_parser("bind", help="Bind or rebind an import to a graph or override.")
    bind.add_argument("name")
    bind.add_argument("--graph", default=None)
    bind.add_argument(
        "--unbound", action="store_true", help="Detach the import from every graph."
    )
    bind.add_argument("--target", dest="target_id", default=None)
    bind.add_argument(
        "--to",
        dest="graph_id",
        default=None,
        help="Graph node ID the --target is pinned to (scoped override).",
    )
    bind.add_argument(
        "--keep-unbound",
        action="store_true",
        help="Record that --target stays unbound in this graph.",
    )
    bind.add_argument(
        "--clear",
        dest="clear_override",
        action="store_true",
        help="Remove the override recorded for --target.",
    )
    bind.add_argument("--reason", default=None)
    bind.add_argument("--revision", default=None)
    add_format_argument(bind)

    edit = commands.add_parser(
        "edit",
        help="Overlay description or synonym corrections without changing the source snapshot.",
    )
    edit.add_argument("name")
    edit.add_argument("target_id")
    edit.add_argument("--input", required=True, help="Patch JSON file or '-' for stdin.")
    edit.add_argument("--reason", required=True)
    edit.add_argument("--revision")
    add_format_argument(edit)

    review = commands.add_parser("review", help="Record a review state on an imported target.")
    review.add_argument("name")
    review.add_argument("target_id")
    review.add_argument("--state", required=True, choices=("validated", "rejected", "unreviewed"))
    review.add_argument("--reviewer", required=True, help="Identity recorded with the review.")
    review.add_argument("--reason", required=True)
    review.add_argument("--revision")
    add_format_argument(review)

    plan = commands.add_parser("plan", help="Preview a three-way refresh from source origin.")
    plan.add_argument("name")
    plan.add_argument("--source", type=Path, default=None)
    add_format_argument(plan)

    propose = commands.add_parser(
        "propose",
        help="Generate and verify a documentation writeback proposal for source files.",
    )
    propose.add_argument("name")
    add_format_argument(propose)

    apply_cmd = commands.add_parser(
        "apply",
        help="Apply a verified writeback proposal after explicit approval.",
    )
    apply_cmd.add_argument("name")
    apply_cmd.add_argument("--proposal", required=True, help="Proposal ID returned by propose.")
    apply_cmd.add_argument(
        "--approval", required=True, help="Non-empty approval note recorded with the write."
    )
    add_format_argument(apply_cmd)

    export_cmd = commands.add_parser(
        "export",
        help="Export a normalized semantic import to another format with a loss report.",
    )
    export_cmd.add_argument("name")
    export_cmd.add_argument(
        "--target-format", required=True, choices=EXPORT_FORMATS, help="Format to export to."
    )
    export_cmd.add_argument(
        "--output", type=Path, default=None, help="Directory to write the exported files to."
    )
    export_cmd.add_argument(
        "--include-content",
        action="store_true",
        help="Include the exported file content in the printed payload.",
    )
    add_format_argument(export_cmd)

    compare = commands.add_parser(
        "compare",
        help="Compare two semantic imports format-neutrally.",
    )
    compare.add_argument("left")
    compare.add_argument("right")
    add_format_argument(compare)

    impact = commands.add_parser(
        "impact",
        help="Trace which imported metrics a field/object change or observe finding may touch.",
    )
    impact.add_argument("--graph", required=True)
    impact.add_argument(
        "--field",
        action="append",
        default=[],
        help="Changed column (schema.object.column or node ID); repeatable.",
    )
    impact.add_argument(
        "--object",
        action="append",
        default=[],
        help="Changed object (schema.object or node ID); repeatable.",
    )
    impact.add_argument(
        "--from-observe",
        action="store_true",
        help="Add the objects of the latest observe digest as changed starts.",
    )
    impact.add_argument("--as-of", default=None, help="Observe digest date for --from-observe.")
    impact.add_argument(
        "--no-lineage",
        action="store_true",
        help="Do not widen the starts downstream through stored lineage.",
    )
    add_format_argument(impact)

    run_cmd = commands.add_parser(
        "run",
        help="Run a scheduled observe-mode refresh across imports in a workspace or graph.",
    )
    run_cmd.add_argument("--workspace", default=None)
    run_cmd.add_argument("--graph", default=None)
    run_cmd.add_argument("--name", action="append", default=[])
    run_cmd.add_argument("--mode", default="observe", choices=("observe",))
    add_format_argument(run_cmd)


def dispatch(args: argparse.Namespace) -> int | None:
    if args.command != "semantic":
        return None
    command = args.semantic_command
    handler = _HANDLERS.get(command)
    if handler is not None:
        return handler(args)
    return 0


def _render(payload: dict[str, Any], *, output_format: str) -> None:
    if output_format == "json":
        print_json(payload)
        return
    if "formats" in payload:
        for item in payload["formats"]:
            if isinstance(item, dict):
                writeback = ",".join(item["writeback"]) or "no-writeback"
                export = "export" if item["export"] else "no-export"
                print(f"{item['name']}\t{writeback}\t{export}\t{item['label']}")
        return
    if "imports" in payload and "digest" not in payload:
        for item in payload["imports"]:
            if isinstance(item, dict):
                graph_label = item.get("graph_name") or "<unbound>"
                print(f"{item['name']}\t{graph_label}\t{item['format_name']}")
        return
    if "digest" in payload:
        print(payload["digest"])
        return
    if "proposal_id" in payload and "files" in payload:
        print(f"Proposal: {payload['proposal_id']} ({len(payload['changes'])} changes)")
        for file_item in payload["files"]:
            if isinstance(file_item, dict) and file_item.get("diff"):
                print(file_item["diff"])
        return
    if "name" in payload:
        print(f"Semantic import: {payload['name']}")
    if "graph_name" in payload:
        print(f"Graph: {payload['graph_name'] or '<unbound>'}")
    if "format_name" in payload:
        print(f"Format: {payload['format_name']} {payload.get('format_version', '')}".rstrip())
    if "complete" in payload:
        print(f"Status: {'complete' if payload['complete'] else 'incomplete'}")
    if "diagnostics" in payload and isinstance(payload["diagnostics"], int):
        print(f"Diagnostics: {payload['diagnostics']}")
    if "changed" in payload:
        print(f"Changed: {'yes' if payload['changed'] else 'no'}")
    if "path" in payload:
        print(f"Path: {payload['path']}")


def _emit(payload: dict[str, Any], lines: list[str], *, output_format: str) -> None:
    if output_format == "json":
        print_json(payload)
    else:
        print("\n".join(lines))


def _run_formats(args: argparse.Namespace) -> int:
    items = semantic_formats_use_case()
    payload: dict[str, Any] = {
        "count": len(items),
        "formats": [item.to_dict() for item in items],
    }
    _render(payload, output_format=args.format)
    return 0


def _run_import(args: argparse.Namespace) -> int:
    result = import_semantic_use_case(
        args.name,
        graph_name=args.graph,
        source_path=args.source,
        format_name=args.semantic_format,
        replace_existing=args.replace,
    )
    payload: dict[str, Any] = {
        **result.document.summary_dict(),
        "changed": result.changed,
        "path": str(result.path),
    }
    if result.changes is not None:
        payload["changes"] = result.changes.to_dict()
    if result.merge:
        payload["merge"] = [item.to_dict() for item in result.merge]
    _render(payload, output_format=args.format)
    return 0 if result.document.complete else 1


def _run_list(args: argparse.Namespace) -> int:
    documents = list_semantic_imports_use_case(graph_name=args.graph)
    payload = {
        "count": len(documents),
        "imports": [item.summary_dict() for item in documents],
    }
    _render(payload, output_format=args.format)
    return 0


def _run_show(args: argparse.Namespace) -> int:
    document = load_semantic_import_use_case(args.name)
    if args.format == "json":
        print_json(document.to_dict(include_source_content=args.include_source))
    else:
        print("\n".join(show_lines(document, include_source=args.include_source)))
    return 0 if document.complete else 1


def _run_bind(args: argparse.Namespace) -> int:
    result = bind_semantic_import_use_case(
        args.name,
        graph_name=args.graph,
        unbound=args.unbound,
        target_id=args.target_id,
        graph_id=args.graph_id,
        keep_unbound=args.keep_unbound,
        clear_override=args.clear_override,
        reason=args.reason,
        expected_revision=args.revision,
    )
    payload = {
        **result.document.summary_dict(),
        "changed": result.changed,
        "path": str(result.path),
    }
    _render(payload, output_format=args.format)
    return 0


def _run_edit(args: argparse.Namespace) -> int:
    result = edit_semantic_source_use_case(
        args.name,
        args.target_id,
        read_semantic_patch(args.input),
        reason=args.reason,
        expected_revision=args.revision,
    )
    payload = {
        **result.document.summary_dict(),
        "changed": result.changed,
        "path": str(result.path),
        "target_id": args.target_id,
    }
    _render(payload, output_format=args.format)
    return 0


def _run_review(args: argparse.Namespace) -> int:
    result = review_semantic_target_use_case(
        args.name,
        args.target_id,
        state=args.state,
        reviewer=args.reviewer,
        reason=args.reason,
        expected_revision=args.revision,
    )
    payload = {
        **result.document.summary_dict(),
        "changed": result.changed,
        "path": str(result.path),
        "reviewer": args.reviewer,
        "state": args.state,
        "target_id": args.target_id,
    }
    _render(payload, output_format=args.format)
    return 0


def _run_plan(args: argparse.Namespace) -> int:
    result = plan_semantic_refresh_use_case(args.name, source_path=args.source)
    payload: dict[str, Any] = {
        **result.document.summary_dict(),
        "changed": result.changed,
        "changes": result.changes.to_dict() if result.changes is not None else None,
        "dropped": list(result.dropped),
        "merge": [item.to_dict() for item in result.merge],
    }
    _render(payload, output_format=args.format)
    return 0


def _run_propose(args: argparse.Namespace) -> int:
    proposal = propose_semantic_writeback_use_case(args.name)
    _render(proposal.to_dict(), output_format=args.format)
    return 0


def _run_apply(args: argparse.Namespace) -> int:
    result = apply_semantic_writeback_use_case(
        args.name,
        args.proposal,
        approval=args.approval,
    )
    payload = result.to_dict()
    _emit(payload, apply_lines(payload), output_format=args.format)
    return 0


def _run_export(args: argparse.Namespace) -> int:
    exported = export_semantic_use_case(
        args.name,
        format_name=args.target_format,
        output_dir=args.output,
    )
    payload = exported.to_dict(include_content=args.include_content or args.output is None)
    if args.output is not None:
        payload["output_dir"] = str(args.output)
    _emit(payload, export_lines(payload), output_format=args.format)
    return 0


def _run_compare(args: argparse.Namespace) -> int:
    comparison = compare_semantic_use_case(args.left, args.right)
    payload = comparison.to_dict()
    _emit(payload, compare_lines(payload), output_format=args.format)
    return 0


def _run_impact(args: argparse.Namespace) -> int:
    result = impact_semantic_use_case(
        graph_name=args.graph,
        field_refs=args.field,
        object_refs=args.object,
        from_observe=args.from_observe,
        as_of=args.as_of,
        include_lineage=not args.no_lineage,
    )
    _render(result.to_dict(), output_format=args.format)
    return 0


def _run_bridge(args: argparse.Namespace) -> int:
    result = run_semantic_bridge_use_case(
        workspace=args.workspace,
        graph_name=args.graph,
        names=args.name,
        mode=args.mode,
    )
    payload = result.to_dict()
    _emit(payload, run_lines(payload), output_format=args.format)
    return 0


_HANDLERS = {
    "apply": _run_apply,
    "bind": _run_bind,
    "compare": _run_compare,
    "edit": _run_edit,
    "export": _run_export,
    "formats": _run_formats,
    "impact": _run_impact,
    "import": _run_import,
    "list": _run_list,
    "plan": _run_plan,
    "propose": _run_propose,
    "review": _run_review,
    "run": _run_bridge,
    "show": _run_show,
}
