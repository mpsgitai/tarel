"""``--format pretty`` layouts for ``tarel metric``, built from the JSON payloads."""

from __future__ import annotations

from typing import Any

from tarel.cli._output import aggregation_text
from tarel.cli._pretty import Pretty


def render_metric_pretty(command: str, payload: dict[str, Any]) -> None:
    page = Pretty.for_stdout()
    if command == "list":
        _listing(page, payload)
    elif command == "show":
        _show(page, payload)
    elif command == "candidates":
        _candidates(page, payload)
    elif command == "check":
        _check(page, payload)
    page.emit()


def add_metric_anchors(page: Pretty, anchors: tuple[dict[str, object], ...]) -> None:
    """The scoped-metric section of a search or context page; nothing when there are none."""
    if not anchors:
        return
    page.section("Scoped metrics", len(anchors))
    for anchor in anchors:
        tags = f"{anchor['scope']} · {anchor['authority']} · {anchor['state']}"
        page.add(f"    {page.style.bold(str(anchor['name']))}  {page.style.dim(tags)}")
        page.add(f"      {page.style.dim('measure:')} {anchor['measure']}")
        aggregation = aggregation_text(anchor.get("aggregation"))
        page.add(f"      {page.style.dim('aggregation:')} {aggregation}")
        alternatives = anchor.get("alternatives")
        if isinstance(alternatives, list) and alternatives:
            note = f"also defined as {', '.join(str(item) for item in alternatives)}"
            page.add(f"      {page.style.warn(note)}")
        guardrails = anchor.get("guardrails")
        if isinstance(guardrails, list):
            page.bullets([str(line) for line in guardrails], indent=6)


def _listing(page: Pretty, payload: dict[str, Any]) -> None:
    metrics = payload["metrics"]
    page.header("metrics", payload["workspace"], [f"{len(metrics)} defined"])
    if not metrics:
        page.text("No scoped metrics yet. Start with 'tarel metric candidates'.", indent=2)
        return
    page.table(
        ["Metric", "Scope", "Concept", "Aggregation", "Authority", "State", "Measure"],
        [
            [
                item["name"],
                _scope(item["scope"]),
                item["concept_key"],
                _aggregation(item["aggregation"]),
                item["authority"],
                page.state(item["state"]),
                f"{item['binding']['object']}.{','.join(item['binding']['fields'])}",
            ]
            for item in metrics
        ],
        flex=6,
    )


def _show(page: Pretty, payload: dict[str, Any]) -> None:
    matches = payload["matches"]
    tags = [f"{len(matches)} definitions"] + (["ambiguous"] if payload["ambiguous"] else [])
    page.header("metric", payload["term"], tags)
    if not matches:
        page.text(f"No metric in {payload['workspace']} matches this term.", indent=2)
        return
    if payload["ambiguous"]:
        page.text(
            "The term means different things in different scopes. Choose one with --system or "
            "--zone; TAREL does not pick a definition for you.",
            indent=2,
            styler=page.style.warn,
        )
    for item in matches:
        metric = item["metric"]
        binding = metric["binding"]
        page.section(metric["name"])
        facts = [
            ("Scope", _scope(metric["scope"])),
            ("ID", metric["id"]),
            ("Authority", f"{metric['authority']} · {metric['state']}"),
            ("Measure", f"{binding['graph']}:{binding['object']}.{','.join(binding['fields'])}"),
            ("Aggregation", _aggregation(metric["aggregation"])),
        ]
        if item["effective_grain"]:
            facts.append(("Grain", f"{item['effective_grain']} ({item['grain_source']})"))
        for name, value in facts:
            page.add(f"    {page.style.dim((name + ':').ljust(13))}{value}")
        if metric["description"]:
            page.text(metric["description"], indent=4)
        page.bullets([page.style.warn(line) for line in item["guardrails"]], indent=4)


def _candidates(page: Pretty, payload: dict[str, Any]) -> None:
    items = payload["candidates"]
    page.header("metric candidates", payload["workspace"], [_scope(payload["scope"])])
    if not items:
        page.text("No unpinned fields annotated as measures in this scope.", indent=2)
        return
    page.table(
        ["Graph", "Object", "Field", "Annotation", "Description"],
        [
            [
                item["graph"],
                item["object"],
                item["field"],
                page.state(item["annotation_state"]),
                item["description"],
            ]
            for item in items
        ],
        flex=4,
    )
    if payload["omitted"]:
        page.footer(limits=[f"{payload['omitted']} more; raise --limit"])


def _check(page: Pretty, payload: dict[str, Any]) -> None:
    counts = payload["counts"]
    page.header("metric check", payload["workspace"], [payload["outcome"]])
    page.summary(
        [
            f"{counts['metrics']} metrics",
            f"{counts['drafts']} drafts",
            f"{counts['errors']} errors",
            f"{counts['warnings']} warnings",
        ]
    )
    if payload["diagnostics"]:
        page.table(
            ["Severity", "Metric", "Code", "Message"],
            [
                [item["severity"], item["metric_id"], item["code"], item["message"]]
                for item in payload["diagnostics"]
            ],
            stylers={0: page.style.bad if payload["outcome"] == "errors" else page.style.warn},
            flex=3,
        )


def _aggregation(rule: dict[str, Any]) -> str:
    value = f"{rule['default_aggregation']} · {rule['additivity']}"
    if rule["time_aggregation"]:
        value += f" · {rule['time_aggregation']} over time"
    return value + (f" · {rule['unit']}" if rule["unit"] else "")


def _scope(scope: dict[str, Any]) -> str:
    if scope["kind"] == "zone":
        return f"zone {scope['system']}:{scope['zone']}"
    if scope["kind"] == "system":
        return f"system {scope['system']}"
    return "workspace"
