"""Plain-text layouts for ``tarel semantic``; ``--format json`` stays the complete payload."""

from __future__ import annotations

from collections import Counter
from typing import Any

from tarel.semantics.contracts import SemanticImportDocument, review_states
from tarel.semantics.model import SemanticDiagnostic

_DIAGNOSTIC_LIMIT = 10
_LIST_LIMIT = 20


def show_lines(document: SemanticImportDocument, *, include_source: bool = False) -> list[str]:
    states = review_states(document)
    lines = [
        f"Semantic import: {document.name}",
        f"Graph: {document.graph_name or '<unbound>'}",
        f"Format: {document.format_name} {document.format_version or ''}".rstrip(),
        f"Status: {'complete' if document.complete else 'incomplete'}",
        f"Revision: {document.revision}",
    ]
    if document.origin is not None:
        lines.append(f"Origin: {document.origin.kind} {document.origin.path}")
    lines.append(f"Source SHA-256: {document.snapshot.sha256}")
    for model in document.models:
        fields = [field for dataset in model.datasets for field in dataset.fields]
        lines += [
            "",
            f"Model {model.name}: {len(model.datasets)} datasets, {len(fields)} fields, "
            f"{len(model.metrics)} metrics, {len(model.relationships)} relationships",
        ]
        for dataset in model.datasets:
            bound = sum(field.graph_node_id is not None for field in dataset.fields)
            target = dataset.graph_node_id or "unbound"
            lines.append(
                f"  dataset {dataset.name} -> {target} [{states.get(dataset.id, 'imported')}]"
                f" fields bound {bound}/{len(dataset.fields)}"
            )
        for metric in model.metrics:
            unresolved = sum(item.target_id is None for item in metric.dependencies)
            detail = f", {unresolved} unresolved dependencies" if unresolved else ""
            kind = f" {metric.kind}" if metric.kind else ""
            state = states.get(metric.id, "imported")
            lines.append(f"  metric {metric.name} [{state}]{kind}{detail}")
    counts = Counter(states.values())
    lines += [
        "",
        "Review states: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"),
        f"Overlays: {len(document.edits)}  Reviews: {len(document.reviews)}  "
        f"Binding overrides: {len(document.binding_overrides)}",
    ]
    levels = Counter(item.level for item in document.diagnostics)
    summary = ", ".join(f"{count} {level}" for level, count in sorted(levels.items()))
    lines.append(f"Diagnostics: {len(document.diagnostics)}" + (f" ({summary})" if summary else ""))
    groups: dict[tuple[str, str], list[SemanticDiagnostic]] = {}
    for item in document.diagnostics:
        groups.setdefault((item.level, item.code), []).append(item)
    for (level, code), items in list(groups.items())[:_DIAGNOSTIC_LIMIT]:
        count = f" x{len(items)}" if len(items) > 1 else ""
        first = items[0]
        lines.append(f"  {level} {code}{count} at {first.source_reference}: {first.message}")
    lines += _more(len(groups), _DIAGNOSTIC_LIMIT, "diagnostic codes")
    if include_source:
        lines += ["", "--- source snapshot", document.snapshot.content.rstrip("\n")]
    lines.append("Use --format json for the complete import.")
    return lines


def compare_lines(payload: dict[str, Any]) -> list[str]:
    verdict = "equivalent" if payload["equivalent"] else "different"
    matched = ", ".join(f"{kind} {count}" for kind, count in payload["matched"].items())
    lines = [f"Compare {payload['left']} <-> {payload['right']}: {verdict}", f"Matched: {matched}"]
    for side in ("only_left", "only_right"):
        for kind, names in payload[side].items():
            if names:
                name = payload["left" if side == "only_left" else "right"]
                lines.append(f"Only in {name} ({kind}): {', '.join(names)}")
    lines.append(f"Differences: {payload['differences_total']}")
    for item in payload["differences"]:
        lines.append(
            f"  {item['kind']} {item['element']} {item['aspect']}: "
            f"{item['left']!r} -> {item['right']!r}"
        )
    lines += _more(payload["differences_total"], len(payload["differences"]), "differences")
    return lines


def export_lines(payload: dict[str, Any]) -> list[str]:
    lines = [
        f"Export {payload['import_name']} -> {payload['format_name']}",
        *(f"  file {item['path']}" for item in payload["files"]),
    ]
    if payload.get("output_dir"):
        lines.append(f"Written to: {payload['output_dir']}")
    losses = payload["losses"]
    lines.append(f"Losses: {len(losses)}")
    lines += [
        f"  {item['code']} {item['target_id']}: {item['message']}"
        for item in losses[:_LIST_LIMIT]
    ]
    lines += _more(len(losses), _LIST_LIMIT, "losses")
    for item in payload["files"]:
        if "content" in item:
            lines += ["", f"--- {item['path']}", item["content"].rstrip("\n")]
    return lines


def apply_lines(payload: dict[str, Any]) -> list[str]:
    return [
        f"Applied proposal {payload['proposal_id']} to {payload['import']['name']}",
        f"Approval: {payload['approval']}",
        *(f"  wrote {path}" for path in payload["files_written"]),
        f"Re-imported: {'changed' if payload['changed'] else 'unchanged'}",
    ]


def run_lines(payload: dict[str, Any]) -> list[str]:
    lines = [f"Run {payload['run_id']} ({payload['mode']}): {payload['count']} imports"]
    for item in payload["items"]:
        error = f" {item['error']}: {item.get('message', '')}" if item.get("error") else ""
        lines.append(f"  {item['name']}\t{item['status']}{error}")
    lines.append(f"Recorded: {payload['path']}")
    return lines


def _more(total: int, shown: int, label: str) -> list[str]:
    return [f"  ... {total - shown} more {label}"] if total > shown else []
