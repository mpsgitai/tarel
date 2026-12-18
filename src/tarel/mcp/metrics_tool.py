"""``tarel_metrics``: read-only scoped metrics; the payload of ``tarel metric --format json``."""

from __future__ import annotations

from typing import Any

from tarel.mcp.contracts import McpFailure
from tarel.sdk import Tarel

METRIC_ACTIONS = frozenset({"list", "show", "check", "candidates"})


def metrics_payload(
    client: Tarel, args: dict[str, Any], *, default_workspace: str | None
) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action not in METRIC_ACTIONS:
        raise McpFailure(
            "invalid_action",
            f"Unsupported metrics action: {action!r}.",
            hint=f"Use one of: {', '.join(sorted(METRIC_ACTIONS))}.",
        )
    workspace = args.get("workspace") or default_workspace
    if not isinstance(workspace, str) or not workspace.strip():
        raise McpFailure(
            "invalid_argument",
            "`workspace` is required (no default workspace is configured).",
            hint="Pass workspace, or start the server with --workspace NAME.",
        )
    system, zone = _optional(args.get("system"), "system"), _optional(args.get("zone"), "zone")
    if action == "list":
        payload = client.metrics.list(workspace, system=system, zone=zone).to_dict()
    elif action == "show":
        term = _optional(args.get("term"), "term")
        if term is None:
            raise McpFailure("invalid_argument", "`term` is required for action='show'.")
        payload = client.metrics.show(workspace, term, system=system, zone=zone).to_dict()
    elif action == "check":
        payload = client.metrics.check(workspace).to_dict()
    else:
        limit = args.get("limit", 20)
        if type(limit) is not int:
            raise McpFailure("invalid_argument", "`limit` must be an integer.")
        payload = client.metrics.candidates(
            workspace, system=system, zone=zone, limit=limit
        ).to_dict()
    return {"status": "ok", "action": action, **payload}


def _optional(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise McpFailure("invalid_argument", f"`{name}` must be a nonempty string.")
    return value
