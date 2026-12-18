"""Read-only `tarel_observe` MCP tool adapter (digest & coverage over stored observations)."""

from __future__ import annotations

from typing import Any

from tarel.mcp.contracts import McpFailure
from tarel.sdk import Tarel

_VALID_ACTIONS = frozenset({"coverage", "digest"})


def observe_payload(
    client: Tarel,
    args: dict[str, Any],
    *,
    default_workspace: str | None = None,
) -> dict[str, Any]:
    """Dispatch read-only `tarel_observe` (never executes live source scans)."""
    action = str(args.get("action") or "digest").strip().lower()
    if action not in _VALID_ACTIONS:
        raise McpFailure(
            "invalid_action",
            f"Unsupported observe action: {action!r}.",
            hint="Use action='digest' or action='coverage'.",
            retryable=True,
        )
    graph = _opt_str(args.get("graph"))
    raw_graphs = args.get("graphs")
    graphs: list[str] = []
    if graph:
        graphs.append(graph)
    if isinstance(raw_graphs, list):
        graphs.extend(
            str(item).strip() for item in raw_graphs if isinstance(item, str) and item.strip()
        )

    workspace = _opt_str(args.get("workspace")) or (None if graphs else default_workspace)
    systems = _str_tuple(args.get("systems"))
    areas = _str_tuple(args.get("areas"))
    zones = _str_tuple(args.get("zones"))

    if action == "coverage":
        res = client.observe.coverage(
            graphs=tuple(graphs),
            workspace=workspace,
            systems=systems,
            areas=areas,
            zones=zones,
        )
        return res.to_dict()

    as_of = _opt_str(args.get("as_of"))
    include_notable = bool(args.get("include_notable", False))
    digest = client.observe.digest(
        graphs=tuple(graphs),
        workspace=workspace,
        systems=systems,
        areas=areas,
        zones=zones,
        as_of=as_of,
        include_notable=include_notable,
    )
    return digest.to_dict()


def _opt_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _str_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item).strip() for item in value if isinstance(item, str) and item.strip())
