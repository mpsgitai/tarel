"""MCP transport adapter for ``tarel mcp serve``.

Imports the optional ``mcp`` package lazily so ``import tarel`` remains zero-dependency.
"""

from __future__ import annotations

import importlib
import json
from typing import Any

from tarel.context.bootstrap import DEFAULT_BOOTSTRAP_BUDGET_TOKENS
from tarel.mcp.contracts import (
    DEFAULT_CONTEXT_MAX_CHARS,
    DEFAULT_CONTEXT_MAX_OBJECTS,
    DEFAULT_FOCUS_LIMIT,
    DEFAULT_GROUNDING_MAX_OBJECTS,
    DEFAULT_LINEAGE_LIMIT,
    DEFAULT_LINEAGE_MAX_HOPS,
    DEFAULT_OBJECTS_LIMIT,
    DEFAULT_SEARCH_LIMIT,
    MCP_SERVER_INSTRUCTIONS,
    McpFailure,
    McpServerConfig,
)
from tarel.mcp.policy import PolicyHook
from tarel.mcp.tools import TarelMcpDispatcher


def _dump(payload: dict[str, Any]) -> str:
    """One line without indentation, as the CLI prints compact JSON: agents pay per token."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _import_mcp_server_class() -> type[Any]:
    for module_name, attr_name in (
        ("mcp.server.mcpserver", "MCPServer"),
        ("mcp.server.fastmcp", "FastMCP"),
    ):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        server_cls = getattr(module, attr_name, None)
        if isinstance(server_cls, type):
            return server_cls
    raise McpFailure(
        "missing_dependency",
        "The optional `mcp` package is required to run `tarel mcp serve`.",
        hint="Install with `pip install 'tarel[mcp]'` (or `uv pip install mcp`).",
    )


def create_mcp_server(
    config: McpServerConfig,
    *,
    policy_hook: PolicyHook | None = None,
) -> tuple[Any, TarelMcpDispatcher]:
    """Build a configured MCP server instance and its underlying dispatcher."""
    server_cls = _import_mcp_server_class()
    dispatcher = TarelMcpDispatcher(config, policy_hook=policy_hook)

    init_kwargs: dict[str, Any] = {"instructions": MCP_SERVER_INSTRUCTIONS}
    server = server_cls("tarel-meta", **init_kwargs)

    @server.tool()
    def tarel_catalog_overview(workspace: str | None = None) -> str:
        """List TAREL workspaces, graphs, focuses, and lineages with compact counts."""
        return _dump(dispatcher.catalog_overview(workspace=workspace))

    @server.tool()
    def tarel_graph_inspect(
        graph: str,
        mode: str = "header",
        namespace: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_OBJECTS_LIMIT,
        object_ids: list[str] | None = None,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> str:
        """Inspect a graph: mode='header', paged mode='objects', or mode='slice' (object labels
        or ids; compact view fitted to budget_tokens, continue with next.cursor)."""
        return _dump(
            dispatcher.graph_inspect(
                graph,
                mode=mode,
                namespace=namespace,
                offset=offset,
                limit=limit,
                object_ids=object_ids,
                view=view,
                budget_tokens=budget_tokens,
                cursor=cursor,
            )
        )

    @server.tool()
    def tarel_search(
        query: str,
        graph: str | None = None,
        workspace: str | None = None,
        mode: str = "lexical",
        limit: int = DEFAULT_SEARCH_LIMIT,
        namespace: str | None = None,
        validated_only: bool = False,
        exclude_graphs: list[str] | None = None,
        diversity: str = "none",
        max_per_graph: int | None = None,
        collapse_duplicates: bool = False,
        include_inventory: bool = True,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> str:
        """Search objects in a graph or workspace (mode: lexical | bm25 | hybrid); workspace
        searches can exclude graphs, cap hits per graph and fold cross-graph duplicates."""
        return _dump(
            dispatcher.search(
                query,
                graph=graph,
                workspace=workspace,
                mode=mode,
                limit=limit,
                namespace=namespace,
                validated_only=validated_only,
                exclude_graphs=exclude_graphs,
                diversity=diversity,
                max_per_graph=max_per_graph,
                collapse_duplicates=collapse_duplicates,
                include_inventory=include_inventory,
                view=view,
                budget_tokens=budget_tokens,
                cursor=cursor,
            )
        )

    @server.tool()
    def tarel_context(
        query: str,
        graph: str | None = None,
        workspace: str | None = None,
        max_objects: int = DEFAULT_CONTEXT_MAX_OBJECTS,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
        mode: str = "lexical",
        namespace: str | None = None,
        validated_only: bool = False,
    ) -> str:
        """Compile a budgeted semantic context packet for a graph or workspace."""
        return _dump(
            dispatcher.context(
                query,
                graph=graph,
                workspace=workspace,
                max_objects=max_objects,
                max_characters=max_characters,
                mode=mode,
                namespace=namespace,
                validated_only=validated_only,
            )
        )

    @server.tool()
    def tarel_context_bootstrap(
        task: str = "",
        graph: str | None = None,
        workspace: str | None = None,
        budget_tokens: int = DEFAULT_BOOTSTRAP_BUDGET_TOKENS,
        mode: str = "bm25",
        namespace: str | None = None,
        systems: list[str] | None = None,
        graphs: list[str] | None = None,
        areas: list[str] | None = None,
        schemas: list[str] | None = None,
        zones: list[str] | None = None,
        focuses: list[str] | None = None,
        validated_only: bool = False,
    ) -> str:
        """Select full, lineage_focus, workspace_scope, or retrieval context under budget_tokens."""
        return _dump(
            dispatcher.context_bootstrap(
                task=task,
                graph=graph,
                workspace=workspace,
                budget_tokens=budget_tokens,
                mode=mode,
                namespace=namespace,
                systems=systems,
                graphs=graphs,
                areas=areas,
                schemas=schemas,
                zones=zones,
                focuses=focuses,
                validated_only=validated_only,
            )
        )

    @server.tool()
    def tarel_grounding(
        question: str | None = None,
        graph: str | None = None,
        workspace: str | None = None,
        object_ids: list[str] | None = None,
        source: str | None = None,
        lineages: list[str] | None = None,
        max_objects: int = DEFAULT_GROUNDING_MAX_OBJECTS,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
    ) -> str:
        """Ground concrete object_ids (columns, types, keys, annotations) or a question bundle."""
        return _dump(
            dispatcher.grounding(
                question=question,
                graph=graph,
                workspace=workspace,
                object_ids=object_ids,
                source=source,
                lineages=lineages,
                max_objects=max_objects,
                max_characters=max_characters,
            )
        )

    @server.tool()
    def tarel_lineage_trace(
        mode: str = "trace",
        reference: str | None = None,
        references: list[str] | None = None,
        direction: str = "up",
        lineage: str | None = None,
        lineages: list[str] | None = None,
        graphs: list[str] | None = None,
        sources: list[str] | None = None,
        workspace: str | None = None,
        auto_catalog: bool = True,
        max_hops: int = DEFAULT_LINEAGE_MAX_HOPS,
        limit: int = DEFAULT_LINEAGE_LIMIT,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> str:
        """Trace one `reference` (direction up | down | both) or a batch of `references`, or
        list a lineage's tables (mode='tables'). Sources resolve automatically when omitted."""
        return _dump(
            dispatcher.lineage_trace(
                mode=mode,
                reference=reference,
                references=references,
                direction=direction,
                lineage=lineage,
                lineages=lineages,
                graphs=graphs,
                sources=sources,
                workspace=workspace,
                auto_catalog=auto_catalog,
                max_hops=max_hops,
                limit=limit,
                view=view,
                budget_tokens=budget_tokens,
                cursor=cursor,
            )
        )

    @server.tool()
    def tarel_focus(
        action: str = "list",
        name: str | None = None,
        limit: int = DEFAULT_FOCUS_LIMIT,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> str:
        """List curated focus scopes (action='list') or inspect one focus (action='show')."""
        return _dump(
            dispatcher.focus(
                action=action, name=name, limit=limit, view=view,
                budget_tokens=budget_tokens, cursor=cursor,
            )
        )

    @server.tool()
    def tarel_metrics(
        action: str = "list",
        workspace: str | None = None,
        term: str | None = None,
        system: str | None = None,
        zone: str | None = None,
        limit: int = 20,
    ) -> str:
        """Scoped metrics and aggregation guardrails: list, show TERM, check, or candidates."""
        return _dump(
            dispatcher.metrics(
                action=action, workspace=workspace, term=term, system=system, zone=zone,
                limit=limit,
            )
        )

    @server.tool()
    def tarel_semantic_inspect(
        action: str = "list",
        name: str | None = None,
        graph: str | None = None,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
    ) -> str:
        """Inspect imported external semantic models: list, show NAME, or formats."""
        return _dump(
            dispatcher.semantic_inspect(
                action=action, name=name, graph=graph, max_characters=max_characters
            )
        )

    @server.tool()
    def tarel_semantic_impact(
        graph: str,
        fields: list[str] | None = None,
        objects: list[str] | None = None,
        from_observe: bool = False,
        as_of: str | None = None,
        include_lineage: bool = True,
    ) -> str:
        """Trace which imported semantic metrics a field, object, or observe finding touches."""
        return _dump(
            dispatcher.semantic_impact(
                graph=graph,
                fields=fields,
                objects=objects,
                from_observe=from_observe,
                as_of=as_of,
                include_lineage=include_lineage,
            )
        )

    @server.tool()
    def tarel_observe(
        action: str = "digest",
        graph: str | None = None,
        graphs: list[str] | None = None,
        workspace: str | None = None,
        systems: list[str] | None = None,
        areas: list[str] | None = None,
        zones: list[str] | None = None,
        as_of: str | None = None,
        include_notable: bool = False,
        compact: bool = True,
        max_entries: int | None = None,
        status_filter: str | None = None,
    ) -> str:
        """Read-only observation digest (action='digest') or coverage ledger (action='coverage')."""
        return _dump(
            dispatcher.observe(
                action=action,
                graph=graph,
                graphs=graphs,
                workspace=workspace,
                systems=systems,
                areas=areas,
                zones=zones,
                as_of=as_of,
                include_notable=include_notable,
                compact=compact,
                max_entries=max_entries,
                status_filter=status_filter,
            )
        )

    if config.profile == "meta-write":

        @server.tool()
        def tarel_annotate_draft(
            graph: str,
            action: str = "apply",
            proposal: dict[str, Any] | None = None,
            objects: list[str] | None = None,
            limit: int = 5,
            missing_only: bool = True,
            source: str = "mcp-agent",
        ) -> str:
            """Plan (action='plan') or apply (action='apply') draft annotations safely."""
            return _dump(
                dispatcher.annotate_draft(
                    graph,
                    proposal,
                    action=action,
                    objects=objects,
                    limit=limit,
                    missing_only=missing_only,
                    source=source,
                )
            )

    return server, dispatcher


def serve_mcp(
    config: McpServerConfig,
    *,
    policy_hook: PolicyHook | None = None,
) -> int:
    """Start the TAREL MCP server over stdio or streamable-http."""
    server, _ = create_mcp_server(config, policy_hook=policy_hook)
    if config.transport == "stdio":
        server.run(transport="stdio")
        return 0

    # Streamable HTTP: pass host/port through settings or run kwargs depending on mcp version.
    settings = getattr(server, "settings", None)
    if settings is not None:
        if hasattr(settings, "host"):
            settings.host = config.host
        if hasattr(settings, "port"):
            settings.port = config.port
        server.run(transport="streamable-http")
    else:
        server.run(transport="streamable-http", host=config.host, port=config.port)
    return 0
