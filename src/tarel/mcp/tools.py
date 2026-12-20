"""Coarse-grained, budget-enforced TAREL MCP tool dispatcher over ``Tarel(state_root)``.

Every tool delegates directly to the TAREL SDK without duplicating domain logic, applies
explicit hard caps and truncation metadata, evaluates the configured :class:`PolicyHook`,
and returns structured errors instead of raw tracebacks.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tarel.budget import MIN_BUDGET_TOKENS
from tarel.context.bootstrap import (
    DEFAULT_BOOTSTRAP_BUDGET_TOKENS,
    MAX_BOOTSTRAP_BUDGET_TOKENS,
    MIN_BOOTSTRAP_BUDGET_TOKENS,
)
from tarel.graph.contracts import GraphNode
from tarel.mcp.contracts import (
    DEFAULT_BUDGET_TOKENS,
    DEFAULT_CONTEXT_MAX_CHARS,
    DEFAULT_CONTEXT_MAX_OBJECTS,
    DEFAULT_FOCUS_LIMIT,
    DEFAULT_GROUNDING_MAX_OBJECTS,
    DEFAULT_LINEAGE_LIMIT,
    DEFAULT_LINEAGE_MAX_HOPS,
    DEFAULT_OBJECTS_LIMIT,
    DEFAULT_SEARCH_LIMIT,
    MAX_BUDGET_TOKENS,
    MAX_CONTEXT_MAX_CHARS,
    MAX_CONTEXT_MAX_OBJECTS,
    MAX_FOCUS_LIMIT,
    MAX_GROUNDING_MAX_OBJECTS,
    MAX_LINEAGE_LIMIT,
    MAX_LINEAGE_MAX_HOPS,
    MAX_OBJECTS_LIMIT,
    MAX_SEARCH_LIMIT,
    MAX_SLICE_OBJECTS,
    VALID_VIEWS,
    McpFailure,
    McpServerConfig,
    clamp_int,
    format_mcp_error,
)
from tarel.mcp.policy import NoOpPolicyHook, PolicyHook, ToolCallContext
from tarel.sdk import Tarel

_VALID_INSPECT_MODES = frozenset({"header", "objects", "slice"})
_VALID_SEARCH_MODES = frozenset({"lexical", "bm25", "hybrid"})
_VALID_LINEAGE_MODES = frozenset({"trace", "tables"})
_VALID_FOCUS_ACTIONS = frozenset({"list", "show"})

READ_ONLY_TOOL_NAMES: tuple[str, ...] = (
    "tarel_catalog_overview",
    "tarel_graph_inspect",
    "tarel_search",
    "tarel_context",
    "tarel_context_bootstrap",
    "tarel_grounding",
    "tarel_lineage_trace",
    "tarel_focus",
    "tarel_metrics",
    "tarel_observe",
    "tarel_semantic_inspect",
    "tarel_semantic_impact",
)
WRITE_TOOL_NAMES: tuple[str, ...] = ("tarel_annotate_draft",)


class TarelMcpDispatcher:
    """Transport-agnostic dispatcher implementing the TAREL MCP tools."""

    def __init__(
        self,
        config: McpServerConfig,
        *,
        policy_hook: PolicyHook | None = None,
    ) -> None:
        self.config = config
        self.policy_hook: PolicyHook = policy_hook if policy_hook is not None else NoOpPolicyHook()
        self._client = Tarel(config.state_root)

    @property
    def client(self) -> Tarel:
        """The underlying explicit-root ``Tarel`` SDK client."""
        return self._client

    @property
    def state_root(self) -> Path:
        return self._client.root

    def available_tools(self) -> tuple[str, ...]:
        """Return tool names enabled for the configured profile."""
        if self.config.profile == "meta-write":
            return READ_ONLY_TOOL_NAMES + WRITE_TOOL_NAMES
        return READ_ONLY_TOOL_NAMES

    def _execute(
        self,
        tool_name: str,
        args: dict[str, Any],
        handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        ctx = ToolCallContext(
            tool_name=tool_name,
            profile=self.config.profile,
            workspace=self.config.workspace,
            state_root=self.state_root,
            args=dict(args),
        )
        try:
            if tool_name in WRITE_TOOL_NAMES and self.config.profile != "meta-write":
                raise McpFailure(
                    "profile_read_only",
                    f"Tool `{tool_name}` is disabled in read-only profile `{self.config.profile}`.",
                    hint=(
                        "Start the server with `--profile meta-write` to enable "
                        "draft annotations."
                    ),
                )
            decision = self.policy_hook.before_tool_call(ctx)
            effective_args = dict(args)
            if decision is not None:
                if not decision.allowed:
                    raise McpFailure(
                        decision.code,
                        decision.reason or f"Policy denied tool `{tool_name}`.",
                        hint=decision.hint,
                    )
                if decision.override_args is not None:
                    effective_args = dict(decision.override_args)
            payload = handler(effective_args)
        except Exception as exc:
            payload = format_mcp_error(exc)

        try:
            return self.policy_hook.after_tool_call(ctx, payload)
        except Exception as hook_exc:
            return format_mcp_error(hook_exc)

    # ------------------------------------------------------------------
    # Tool 1: tarel_catalog_overview
    # ------------------------------------------------------------------
    def catalog_overview(self, *, workspace: str | None = None) -> dict[str, Any]:
        return self._execute(
            "tarel_catalog_overview",
            {"workspace": workspace},
            self._handle_catalog_overview,
        )

    def _handle_catalog_overview(self, args: dict[str, Any]) -> dict[str, Any]:
        selected_ws = args.get("workspace") or self.config.workspace
        workspace_names = self._client.workspace.list()
        workspaces_summary: list[dict[str, Any]] = []
        for ws_name in workspace_names:
            if selected_ws is not None and ws_name != selected_ws:
                continue
            ws_doc = self._client.workspace.load(ws_name)
            workspaces_summary.append(
                {
                    "name": ws_doc.name,
                    "description": ws_doc.description,
                    "system_count": len(ws_doc.systems),
                    "systems": [
                        {"name": sys_obj.name, "graphs": list(sys_obj.graphs)}
                        for sys_obj in ws_doc.systems
                    ],
                    "relationship_count": len(ws_doc.relationships),
                }
            )
        if selected_ws is not None and not workspaces_summary:
            raise McpFailure(
                "workspace_not_found",
                f"Workspace not found: {selected_ws}",
                hint=(
                    f"Available workspaces: {', '.join(workspace_names) or '(none)'}."
                ),
            )

        graphs_summary: list[dict[str, Any]] = []
        for graph_name in self._client.graph.list():
            header = self._client.graph.header(graph_name)
            graphs_summary.append(
                {
                    "name": header.name,
                    "catalog": header.catalog,
                    "connector": header.connector,
                    "dialect": header.dialect,
                    "object_count": header.object_count,
                    "node_count": header.node_count,
                    "edge_count": header.edge_count,
                    "revision": header.revision,
                }
            )

        focuses_summary: list[dict[str, Any]] = []
        for focus_name in self._client.focus.list():
            focus_doc = self._client.focus.load(focus_name)
            focuses_summary.append(
                {
                    "name": focus_doc.name,
                    "seed": focus_doc.seed,
                    "member_count": len(focus_doc.members),
                    "hop_count": len(focus_doc.hops),
                }
            )

        lineages_summary: list[dict[str, Any]] = []
        for lineage_name in self._client.lineage.list():
            status = self._client.lineage.status(lineage_name)
            tables = self._client.lineage.tables(lineage_name)
            lineages_summary.append(
                {
                    "name": lineage_name,
                    "table_count": len(tables),
                    "status": status.to_dict(),
                }
            )

        return {
            "status": "ok",
            "state_root": str(self.state_root),
            "profile": self.config.profile,
            "default_workspace": self.config.workspace,
            "counts": {
                "workspaces": len(workspaces_summary),
                "graphs": len(graphs_summary),
                "focuses": len(focuses_summary),
                "lineages": len(lineages_summary),
            },
            "workspaces": workspaces_summary,
            "graphs": graphs_summary,
            "focuses": focuses_summary,
            "lineages": lineages_summary,
        }

    # ------------------------------------------------------------------
    # Tool 2: tarel_graph_inspect
    # ------------------------------------------------------------------
    def graph_inspect(
        self,
        graph: str,
        *,
        mode: str = "header",
        namespace: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_OBJECTS_LIMIT,
        object_ids: Sequence[str] | None = None,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_graph_inspect",
            {
                "graph": graph,
                "mode": mode,
                "namespace": namespace,
                "offset": offset,
                "limit": limit,
                "object_ids": list(object_ids) if object_ids is not None else None,
                "view": view,
                "budget_tokens": budget_tokens,
                "cursor": cursor,
            },
            self._handle_graph_inspect,
        )

    def _handle_graph_inspect(self, args: dict[str, Any]) -> dict[str, Any]:
        graph_name = _require_non_empty_str(args.get("graph"), "graph")
        mode = str(args.get("mode") or "header").strip().lower()
        if mode not in _VALID_INSPECT_MODES:
            raise McpFailure(
                "invalid_mode",
                f"Unsupported inspect mode: {mode!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_INSPECT_MODES))}.",
            )
        namespace = _optional_str(args.get("namespace"))

        if mode == "header":
            header = self._client.graph.header(graph_name)
            return {
                "status": "ok",
                "mode": "header",
                "header": header.to_dict(),
                "truncated": False,
            }

        if mode == "objects":
            offset_val, _ = clamp_int(
                args.get("offset", 0),
                minimum=0,
                maximum=1_000_000,
                field_name="offset",
            )
            limit_val, limit_clamped = clamp_int(
                args.get("limit", DEFAULT_OBJECTS_LIMIT),
                minimum=1,
                maximum=MAX_OBJECTS_LIMIT,
                field_name="limit",
            )
            page = self._client.graph.objects(
                graph_name,
                namespace=namespace,
                offset=offset_val,
                limit=limit_val,
            )
            truncated = page.next_offset is not None or limit_clamped
            return {
                "status": "ok",
                "mode": "objects",
                "graph": graph_name,
                "namespace": namespace,
                "offset": page.offset,
                "limit": page.limit,
                "total_count": page.total_objects,
                "next_offset": page.next_offset,
                "truncated": truncated,
                "objects": [_compact_object_node(node) for node in page.objects],
            }

        # mode == "slice"
        raw_ids = args.get("object_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise McpFailure(
                "missing_object_ids",
                "Parameter `object_ids` is required when `mode='slice'`.",
                hint=(
                    "Pass a non-empty list of object IDs from `tarel_search` or "
                    "`tarel_graph_inspect(mode='objects')`."
                ),
            )
        cleaned_ids = tuple(str(item).strip() for item in raw_ids if str(item).strip())
        if not cleaned_ids:
            raise McpFailure(
                "missing_object_ids",
                "Parameter `object_ids` must contain at least one non-empty object ID.",
            )
        view, budget, clamped_to = _view_and_budget(args)
        if view == "compact":
            payload = self._client.graph.slice_compact(
                graph_name, cleaned_ids, namespace=namespace, **budget,
            )
            return {"mode": "slice", **_compact_envelope(payload, clamped_to)}
        if len(cleaned_ids) > MAX_SLICE_OBJECTS:
            raise McpFailure(
                "too_many_objects",
                f"view='full' reads at most {MAX_SLICE_OBJECTS} objects at once.",
                hint="Use view='compact' with budget_tokens and cursor, or fewer object_ids.",
                retryable=True,
                details={"maximum": MAX_SLICE_OBJECTS, "param": "object_ids"},
            )
        graph_slice = self._client.graph.slice(graph_name, cleaned_ids, namespace=namespace)
        return {"status": "ok", "mode": "slice", **graph_slice.to_dict()}

    # ------------------------------------------------------------------
    # Tool 3: tarel_search
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        graph: str | None = None,
        workspace: str | None = None,
        mode: str = "lexical",
        limit: int = DEFAULT_SEARCH_LIMIT,
        namespace: str | None = None,
        validated_only: bool = False,
        exclude_graphs: Sequence[str] | None = None,
        diversity: str = "none",
        max_per_graph: int | None = None,
        collapse_duplicates: bool = False,
        include_inventory: bool = True,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_search",
            {
                "query": query,
                "graph": graph,
                "workspace": workspace,
                "mode": mode,
                "limit": limit,
                "namespace": namespace,
                "validated_only": validated_only,
                "exclude_graphs": list(exclude_graphs) if exclude_graphs is not None else None,
                "diversity": diversity,
                "max_per_graph": max_per_graph,
                "collapse_duplicates": collapse_duplicates,
                "include_inventory": include_inventory,
                "view": view,
                "budget_tokens": budget_tokens,
                "cursor": cursor,
            },
            self._handle_search,
        )

    def _handle_search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _require_non_empty_str(args.get("query"), "query")
        mode = str(args.get("mode") or "lexical").strip().lower()
        if mode not in _VALID_SEARCH_MODES:
            raise McpFailure(
                "invalid_mode",
                f"Unsupported search mode: {mode!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_SEARCH_MODES))}.",
            )
        limit_val, limit_clamped = clamp_int(
            args.get("limit", DEFAULT_SEARCH_LIMIT),
            minimum=1,
            maximum=MAX_SEARCH_LIMIT,
            field_name="limit",
        )
        graph_name, ws_name = self._resolve_scope(args.get("graph"), args.get("workspace"))
        namespace = _optional_str(args.get("namespace"))
        validated_only = bool(args.get("validated_only", False))

        view, budget, clamped_to = _view_and_budget(args)
        workspace_options: dict[str, Any] = {
            "exclude_graphs": _string_tuple_arg(args.get("exclude_graphs"), "exclude_graphs"),
            "diversity": str(args.get("diversity") or "none"),
            "max_per_graph": args.get("max_per_graph"),
            "collapse_duplicates": bool(args.get("collapse_duplicates", False)),
        }
        if graph_name is not None:
            if workspace_options != {"exclude_graphs": (), "diversity": "none",
                                     "max_per_graph": None, "collapse_duplicates": False}:
                raise McpFailure(
                    "invalid_search_option",
                    "exclude_graphs, diversity, max_per_graph and collapse_duplicates "
                    "compare graphs and need `workspace`.",
                    hint="Search with `workspace`, or drop these options.",
                    retryable=True,
                )
            results = self._client.search.graph(
                graph_name,
                query,
                limit=limit_val,
                namespace=namespace,
                mode=mode,
                validated_only=validated_only,
            )
        else:
            assert ws_name is not None
            results = self._client.search.workspace(
                ws_name,
                query,
                schemas=(namespace,) if namespace else (),
                limit=limit_val,
                mode=mode,
                validated_only=validated_only,
                **workspace_options,
            )
        include_inventory = bool(args.get("include_inventory", True))
        if view == "full":
            return {"status": "ok", **results.to_dict(include_inventory=include_inventory)}
        payload = results.to_compact_dict(
            include_inventory=include_inventory, limit=limit_val, **budget,
        )
        envelope = _compact_envelope(payload, clamped_to)
        if limit_clamped:
            envelope["limit_clamped_to"] = limit_val
        return envelope

    # ------------------------------------------------------------------
    # Tool 4: tarel_context
    # ------------------------------------------------------------------
    def context(
        self,
        query: str,
        *,
        graph: str | None = None,
        workspace: str | None = None,
        max_objects: int = DEFAULT_CONTEXT_MAX_OBJECTS,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
        mode: str = "lexical",
        namespace: str | None = None,
        validated_only: bool = False,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_context",
            {
                "query": query,
                "graph": graph,
                "workspace": workspace,
                "max_objects": max_objects,
                "max_characters": max_characters,
                "mode": mode,
                "namespace": namespace,
                "validated_only": validated_only,
            },
            self._handle_context,
        )

    def _handle_context(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _require_non_empty_str(args.get("query"), "query")
        mode = str(args.get("mode") or "lexical").strip().lower()
        if mode not in _VALID_SEARCH_MODES:
            raise McpFailure(
                "invalid_mode",
                f"Unsupported context search mode: {mode!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_SEARCH_MODES))}.",
            )
        max_obj, obj_clamped = clamp_int(
            args.get("max_objects", DEFAULT_CONTEXT_MAX_OBJECTS),
            minimum=1,
            maximum=MAX_CONTEXT_MAX_OBJECTS,
            field_name="max_objects",
        )
        max_chars, chars_clamped = clamp_int(
            args.get("max_characters", DEFAULT_CONTEXT_MAX_CHARS),
            minimum=1_000,
            maximum=MAX_CONTEXT_MAX_CHARS,
            field_name="max_characters",
        )
        graph_name, ws_name = self._resolve_scope(args.get("graph"), args.get("workspace"))
        namespace = _optional_str(args.get("namespace"))
        validated_only = bool(args.get("validated_only", False))

        seed_limit = min(3, max_obj)
        if graph_name is not None:
            packet = self._client.context.graph(
                graph_name,
                query,
                namespace=namespace,
                seed_limit=seed_limit,
                max_objects=max_obj,
                max_characters=max_chars,
                mode=mode,
                validated_only=validated_only,
            )
        else:
            assert ws_name is not None
            schemas = (namespace,) if namespace else ()
            packet = self._client.context.workspace(
                ws_name,
                query,
                schemas=schemas,
                seed_limit=seed_limit,
                max_objects=max_obj,
                max_characters=max_chars,
                mode=mode,
                validated_only=validated_only,
            )

        packet_dict = packet.to_dict()
        omissions = packet.omissions
        truncated = bool(
            obj_clamped
            or chars_clamped
            or omissions.objects > 0
            or omissions.joins > 0
            or omissions.fields > 0
            or omissions.paths > 0
            or bool(omissions.reasons)
        )
        return {
            "status": "ok",
            "scope": {"graph": graph_name, "workspace": ws_name},
            "budget": {
                "max_objects": max_obj,
                "max_characters": max_chars,
            },
            "returned_objects": len(packet.objects),
            "total_count": len(packet.objects) + omissions.objects,
            "truncated": truncated,
            "context": packet_dict,
        }

    # ------------------------------------------------------------------
    # Tool 4b: tarel_context_bootstrap
    # ------------------------------------------------------------------
    def context_bootstrap(
        self,
        *,
        task: str = "",
        graph: str | None = None,
        workspace: str | None = None,
        budget_tokens: int = DEFAULT_BOOTSTRAP_BUDGET_TOKENS,
        mode: str = "bm25",
        namespace: str | None = None,
        systems: Sequence[str] | None = None,
        graphs: Sequence[str] | None = None,
        areas: Sequence[str] | None = None,
        schemas: Sequence[str] | None = None,
        zones: Sequence[str] | None = None,
        focuses: Sequence[str] | None = None,
        validated_only: bool = False,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_context_bootstrap",
            {
                "task": task,
                "graph": graph,
                "workspace": workspace,
                "budget_tokens": budget_tokens,
                "mode": mode,
                "namespace": namespace,
                "systems": list(systems) if systems is not None else None,
                "graphs": list(graphs) if graphs is not None else None,
                "areas": list(areas) if areas is not None else None,
                "schemas": list(schemas) if schemas is not None else None,
                "zones": list(zones) if zones is not None else None,
                "focuses": list(focuses) if focuses is not None else None,
                "validated_only": validated_only,
            },
            self._handle_context_bootstrap,
        )

    def _handle_context_bootstrap(self, args: dict[str, Any]) -> dict[str, Any]:
        task = str(args.get("task") or "")
        mode = str(args.get("mode") or "bm25").strip().lower()
        if mode not in _VALID_SEARCH_MODES:
            raise McpFailure(
                "invalid_mode",
                f"Unsupported context search mode: {mode!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_SEARCH_MODES))}.",
            )
        budget, _budget_clamped = clamp_int(
            args.get("budget_tokens", DEFAULT_BOOTSTRAP_BUDGET_TOKENS),
            minimum=MIN_BOOTSTRAP_BUDGET_TOKENS,
            maximum=MAX_BOOTSTRAP_BUDGET_TOKENS,
            field_name="budget_tokens",
        )
        graph_name, ws_name = self._resolve_scope(args.get("graph"), args.get("workspace"))
        namespace = _optional_str(args.get("namespace"))
        validated_only = bool(args.get("validated_only", False))
        result = self._client.context.bootstrap(
            graph=graph_name,
            workspace=ws_name,
            task=task,
            budget_tokens=budget,
            namespace=namespace,
            systems=_string_tuple_arg(args.get("systems"), "systems"),
            graphs=_string_tuple_arg(args.get("graphs"), "graphs"),
            areas=_string_tuple_arg(args.get("areas"), "areas"),
            schemas=_string_tuple_arg(args.get("schemas"), "schemas"),
            zones=_string_tuple_arg(args.get("zones"), "zones"),
            focuses=_string_tuple_arg(args.get("focuses"), "focuses"),
            mode=mode,
            validated_only=validated_only,
        )
        return {"status": "ok", **result.to_dict()}

    # ------------------------------------------------------------------
    # Tool 5: tarel_grounding
    # ------------------------------------------------------------------
    def grounding(
        self,
        *,
        question: str | None = None,
        graph: str | None = None,
        workspace: str | None = None,
        object_ids: Sequence[str] | None = None,
        source: str | None = None,
        lineages: Sequence[str] | None = None,
        max_objects: int = DEFAULT_GROUNDING_MAX_OBJECTS,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_grounding",
            {
                "question": question,
                "graph": graph,
                "workspace": workspace,
                "object_ids": list(object_ids) if object_ids is not None else None,
                "source": source,
                "lineages": list(lineages) if lineages is not None else None,
                "max_objects": max_objects,
                "max_characters": max_characters,
            },
            self._handle_grounding,
        )

    def _handle_grounding(self, args: dict[str, Any]) -> dict[str, Any]:
        question = _optional_str(args.get("question"))
        raw_ids = args.get("object_ids")
        source = _optional_str(args.get("source"))
        lineage_names = _string_tuple_arg(args.get("lineages"), "lineages")

        max_obj, obj_clamped = clamp_int(
            args.get("max_objects", DEFAULT_GROUNDING_MAX_OBJECTS),
            minimum=1,
            maximum=MAX_GROUNDING_MAX_OBJECTS,
            field_name="max_objects",
        )
        max_chars, chars_clamped = clamp_int(
            args.get("max_characters", DEFAULT_CONTEXT_MAX_CHARS),
            minimum=1_000,
            maximum=MAX_CONTEXT_MAX_CHARS,
            field_name="max_characters",
        )

        if raw_ids is not None:
            if not isinstance(raw_ids, list) or not raw_ids:
                raise McpFailure(
                    "invalid_argument",
                    "Parameter `object_ids` must be a non-empty list of object IDs "
                    "or table references.",
                )
            graph_name = _optional_str(args.get("graph"))
            if graph_name is None:
                raise McpFailure(
                    "missing_graph",
                    "Grounding concrete `object_ids` requires `graph`.",
                    hint="Pass the catalog `graph` name owning the requested `object_ids`.",
                )
            cleaned_ids = tuple(str(item).strip() for item in raw_ids if str(item).strip())
            if not cleaned_ids:
                raise McpFailure(
                    "invalid_argument",
                    "Parameter `object_ids` must contain at least one non-empty ID.",
                )
            bounded_ids = cleaned_ids[:max_obj]
            assets: list[dict[str, Any]] = []
            used_chars = 0
            truncated_by_chars = False
            for ref in bounded_ids:
                asset_dict = _compact_grounding_asset(
                    self._client.grounding.describe(graph_name, ref, source=source)
                )
                serialized_len = len(json.dumps(asset_dict, ensure_ascii=False))
                if assets and used_chars + serialized_len > max_chars:
                    truncated_by_chars = True
                    break
                if not assets and serialized_len > max_chars:
                    asset_dict = _trim_asset_to_budget(asset_dict, max_chars)
                    truncated_by_chars = True
                    used_chars += len(json.dumps(asset_dict, ensure_ascii=False))
                    assets.append(asset_dict)
                    break
                used_chars += serialized_len
                assets.append(asset_dict)

            omitted_objects = len(cleaned_ids) - len(assets)
            truncated = bool(
                obj_clamped
                or chars_clamped
                or omitted_objects > 0
                or truncated_by_chars
            )
            return {
                "status": "ok",
                "mode": "assets",
                "graph": graph_name,
                "budget": {"max_objects": max_obj, "max_characters": max_chars},
                "returned_count": len(assets),
                "omitted_objects": omitted_objects,
                "total_count": len(cleaned_ids),
                "truncated": truncated,
                "assets": assets,
            }

        if question is None:
            raise McpFailure(
                "missing_grounding_input",
                "Provide either `object_ids` (with `graph`) or `question` "
                "(with `graph` or `workspace`).",
                hint=(
                    "Use `object_ids` for exact table/column grounding or `question` "
                    "for a full grounding bundle."
                ),
            )

        graph_name, ws_name = self._resolve_scope(args.get("graph"), args.get("workspace"))
        bundle = self._client.grounding.context(
            question,
            graph=graph_name,
            workspace=ws_name,
            lineages=lineage_names,
            sources=(source,) if source is not None else (),
            seed_limit=min(3, max_obj),
            max_objects=max_obj,
            max_characters=max_chars,
        )
        omissions = bundle.context.omissions
        truncated = bool(
            obj_clamped
            or chars_clamped
            or omissions.objects > 0
            or omissions.joins > 0
            or omissions.fields > 0
            or bool(omissions.reasons)
        )
        return {
            "status": "ok",
            "mode": "bundle",
            "scope": {"graph": graph_name, "workspace": ws_name},
            "returned_objects": len(bundle.context.objects),
            "total_count": len(bundle.context.objects) + omissions.objects,
            "truncated": truncated,
            "grounding": bundle.to_dict(),
        }

    # ------------------------------------------------------------------
    # Tool 6: tarel_lineage_trace
    # ------------------------------------------------------------------
    def lineage_trace(
        self,
        *,
        mode: str = "trace",
        reference: str | None = None,
        references: Sequence[str] | None = None,
        direction: str = "up",
        lineage: str | None = None,
        lineages: Sequence[str] | None = None,
        graphs: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
        workspace: str | None = None,
        auto_catalog: bool = True,
        max_hops: int = DEFAULT_LINEAGE_MAX_HOPS,
        limit: int = DEFAULT_LINEAGE_LIMIT,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_lineage_trace",
            {
                "mode": mode,
                "reference": reference,
                "references": list(references) if references is not None else None,
                "direction": direction,
                "lineage": lineage,
                "lineages": list(lineages) if lineages is not None else None,
                "graphs": list(graphs) if graphs is not None else None,
                "sources": list(sources) if sources is not None else None,
                "workspace": workspace,
                "auto_catalog": auto_catalog,
                "max_hops": max_hops,
                "limit": limit,
                "view": view,
                "budget_tokens": budget_tokens,
                "cursor": cursor,
            },
            self._handle_lineage_trace,
        )

    def _handle_lineage_trace(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "trace").strip().lower()
        if mode not in _VALID_LINEAGE_MODES:
            raise McpFailure(
                "invalid_mode",
                f"Unsupported lineage mode: {mode!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_LINEAGE_MODES))}.",
                retryable=True,
            )
        single_lineage = _optional_str(args.get("lineage"))
        lineage_names = _string_tuple_arg(args.get("lineages"), "lineages")
        if single_lineage and single_lineage not in lineage_names:
            lineage_names = (single_lineage, *lineage_names)

        if mode == "tables":
            if len(lineage_names) != 1:
                raise McpFailure(
                    "missing_lineage",
                    "Mode `tables` requires exactly one lineage document name in `lineage`.",
                    hint="Call `tarel_catalog_overview` to list available lineage documents.",
                    retryable=True,
                )
            limit_val, limit_clamped = clamp_int(
                args.get("limit", DEFAULT_LINEAGE_LIMIT),
                minimum=1,
                maximum=MAX_LINEAGE_LIMIT,
                field_name="limit",
            )
            all_tables = self._client.lineage.tables(lineage_names[0])
            sliced = all_tables[:limit_val]
            return {
                "status": "ok",
                "mode": "tables",
                "lineage": lineage_names[0],
                "returned_count": len(sliced),
                "total_count": len(all_tables),
                "truncated": len(all_tables) > limit_val or limit_clamped,
                "tables": [item.to_dict() for item in sliced],
            }

        sources: dict[str, Any] = {
            "sources": _string_tuple_arg(args.get("sources"), "sources"),
            "lineages": lineage_names,
            "graphs": _string_tuple_arg(args.get("graphs"), "graphs"),
            "workspace": _optional_str(args.get("workspace")),
            "auto_catalog": bool(args.get("auto_catalog", True)),
        }
        max_hops_val, _ = clamp_int(
            args.get("max_hops", DEFAULT_LINEAGE_MAX_HOPS),
            minimum=1,
            maximum=MAX_LINEAGE_MAX_HOPS,
            field_name="max_hops",
        )
        direction = str(args.get("direction") or "up").strip().lower()
        references = _string_tuple_arg(args.get("references"), "references")
        if references:
            if args.get("reference") is not None:
                raise McpFailure(
                    "invalid_argument",
                    "Pass either `reference` (one trace) or `references` (a batch), not both.",
                    retryable=True,
                )
            _require_compact(args, "a batch")
            payload = self._client.lineage.batch_compact(
                references, **sources, direction=direction, max_hops=max_hops_val,
            )
            return {"status": "ok", "mode": "batch", **payload}

        reference = _require_non_empty_str(args.get("reference"), "reference")
        view, budget, clamped_to = _view_and_budget(args)
        if view == "full":
            resolved = self._client.lineage.resolve_sources(**sources)
            trace = self._client.lineage.trace(
                reference,
                lineages=resolved.lineage_names,
                graphs=resolved.graph_names,
                direction=direction,
                max_hops=max_hops_val,
            )
            return {"status": "ok", **trace.to_dict(), "resolution": resolved.to_dict()}
        payload = self._client.lineage.trace_compact(
            reference, **sources, direction=direction, max_hops=max_hops_val, **budget,
        )
        return _compact_envelope(payload, clamped_to)

    # ------------------------------------------------------------------
    # Tool 7: tarel_focus
    # ------------------------------------------------------------------
    def focus(
        self,
        *,
        action: str = "list",
        name: str | None = None,
        limit: int = DEFAULT_FOCUS_LIMIT,
        view: str = "compact",
        budget_tokens: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_focus",
            {"action": action, "name": name, "limit": limit, "view": view,
             "budget_tokens": budget_tokens, "cursor": cursor},
            self._handle_focus,
        )

    def semantic_inspect(
        self,
        *,
        action: str = "list",
        name: str | None = None,
        graph: str | None = None,
        max_characters: int = DEFAULT_CONTEXT_MAX_CHARS,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_semantic_inspect",
            {"action": action, "name": name, "graph": graph, "max_characters": max_characters},
            self._handle_semantic_inspect,
        )

    def _handle_semantic_inspect(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        if action == "formats":
            items = self._client.semantic.formats()
            return {
                "status": "ok",
                "count": len(items),
                "formats": [item.to_dict() for item in items],
            }
        if action == "list":
            docs = self._client.semantic.list(graph=args.get("graph"))
            return {
                "status": "ok",
                "count": len(docs),
                "imports": [item.summary_dict() for item in docs],
            }
        if action == "show":
            name = args.get("name")
            if not isinstance(name, str) or not name.strip():
                raise McpFailure("missing_name", "action='show' requires a semantic import name.")
            max_chars, chars_clamped = clamp_int(
                args.get("max_characters", DEFAULT_CONTEXT_MAX_CHARS),
                minimum=1_000,
                maximum=MAX_CONTEXT_MAX_CHARS,
                field_name="max_characters",
            )
            doc = self._client.semantic.load(name.strip())
            payload = doc.to_dict(include_source_content=False)
            characters = len(json.dumps(payload, ensure_ascii=False))
            if characters <= max_chars:
                return {"status": "ok", **payload}
            # The hard cap holds: an import larger than the budget comes back as its summary.
            return {
                "status": "ok",
                "truncated": True,
                "truncated_reason": "max_characters",
                "characters": characters,
                "budget": {"max_characters": max_chars, "clamped": chars_clamped},
                "summary": doc.summary_dict(),
                "hint": (
                    f"Raise max_characters (up to {MAX_CONTEXT_MAX_CHARS}) or read the full "
                    f"import with `tarel semantic show {doc.name} --format json`."
                ),
            }
        raise McpFailure(
            "invalid_action",
            f"Unsupported semantic_inspect action: {action!r}.",
            hint="Use one of: list, show, formats.",
        )

    def semantic_impact(
        self,
        *,
        graph: str,
        fields: list[str] | None = None,
        objects: list[str] | None = None,
        from_observe: bool = False,
        as_of: str | None = None,
        include_lineage: bool = True,
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_semantic_impact",
            {
                "graph": graph,
                "fields": fields or [],
                "objects": objects or [],
                "from_observe": from_observe,
                "as_of": as_of,
                "include_lineage": include_lineage,
            },
            self._handle_semantic_impact,
        )

    def _handle_semantic_impact(self, args: dict[str, Any]) -> dict[str, Any]:
        graph = str(args.get("graph") or "").strip()
        if not graph:
            raise McpFailure("missing_graph", "tarel_semantic_impact requires a graph name.")
        result = self._client.semantic.impact(
            graph=graph,
            fields=tuple(str(item) for item in (args.get("fields") or ())),
            objects=tuple(str(item) for item in (args.get("objects") or ())),
            from_observe=bool(args.get("from_observe", False)),
            as_of=args.get("as_of"),
            include_lineage=bool(args.get("include_lineage", True)),
        )
        return {"status": "ok", **result.to_dict()}

    def _handle_focus(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        if action not in _VALID_FOCUS_ACTIONS:
            raise McpFailure(
                "invalid_action",
                f"Unsupported focus action: {action!r}.",
                hint=f"Use one of: {', '.join(sorted(_VALID_FOCUS_ACTIONS))}.",
            )
        limit_val, limit_clamped = clamp_int(
            args.get("limit", DEFAULT_FOCUS_LIMIT),
            minimum=1,
            maximum=MAX_FOCUS_LIMIT,
            field_name="limit",
        )
        if action == "list":
            names = self._client.focus.list()
            sliced = names[:limit_val]
            items = []
            for focus_name in sliced:
                doc = self._client.focus.load(focus_name)
                items.append(
                    {
                        "name": doc.name,
                        "seed": doc.seed,
                        "member_count": len(doc.members),
                        "hop_count": len(doc.hops),
                    }
                )
            return {
                "status": "ok",
                "action": "list",
                "returned_count": len(items),
                "total_count": len(names),
                "truncated": len(names) > limit_val or limit_clamped,
                "focuses": items,
            }

        focus_name = _require_non_empty_str(args.get("name"), "name")
        view, budget, clamped_to = _view_and_budget(args)
        if view == "full":
            return {
                "status": "ok", "action": "show",
                **self._client.focus.load(focus_name).to_dict(),
            }
        payload = self._client.focus.show_compact(focus_name, **budget)
        return {"action": "show", **_compact_envelope(payload, clamped_to)}

    # ------------------------------------------------------------------
    # Tool 7b: tarel_metrics
    # ------------------------------------------------------------------
    def metrics(
        self,
        action: str = "list",
        workspace: str | None = None,
        *,
        term: str | None = None,
        system: str | None = None,
        zone: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        from tarel.mcp.metrics_tool import metrics_payload

        return self._execute(
            "tarel_metrics",
            {"action": action, "workspace": workspace, "term": term, "system": system,
             "zone": zone, "limit": limit},
            lambda args: metrics_payload(
                self._client, args, default_workspace=self.config.workspace
            ),
        )

    # ------------------------------------------------------------------
    # Tool 7c: tarel_observe (read-only over stored sketches/signals)
    # ------------------------------------------------------------------
    def observe(
        self,
        action: str = "digest",
        *,
        graph: str | None = None,
        graphs: Sequence[str] | None = None,
        workspace: str | None = None,
        systems: Sequence[str] | None = None,
        areas: Sequence[str] | None = None,
        zones: Sequence[str] | None = None,
        as_of: str | None = None,
        include_notable: bool = False,
        compact: bool = True,
        max_entries: int | None = None,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        from tarel.mcp.observe_tool import observe_payload

        return self._execute(
            "tarel_observe",
            {
                "action": action,
                "areas": list(areas) if areas is not None else None,
                "as_of": as_of,
                "compact": compact,
                "graph": graph,
                "graphs": list(graphs) if graphs is not None else None,
                "include_notable": include_notable,
                "max_entries": max_entries,
                "status_filter": status_filter,
                "systems": list(systems) if systems is not None else None,
                "workspace": workspace,
                "zones": list(zones) if zones is not None else None,
            },
            lambda args: observe_payload(
                self._client, args, default_workspace=self.config.workspace
            ),
        )

    # ------------------------------------------------------------------
    # Tool 8: tarel_annotate_draft (meta-write profile only)
    # ------------------------------------------------------------------
    def annotate_draft(
        self,
        graph: str,
        proposal: dict[str, Any] | None = None,
        *,
        action: str = "apply",
        objects: Sequence[str] | None = None,
        limit: int = 5,
        missing_only: bool = True,
        source: str = "mcp-agent",
    ) -> dict[str, Any]:
        return self._execute(
            "tarel_annotate_draft",
            {
                "graph": graph,
                "action": action,
                "proposal": proposal,
                "objects": list(objects) if objects is not None else None,
                "limit": limit,
                "missing_only": missing_only,
                "source": source,
            },
            self._handle_annotate_draft,
        )

    def _handle_annotate_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        graph_name = _require_non_empty_str(args.get("graph"), "graph")
        action = str(args.get("action") or "apply").strip().lower()
        if action not in {"plan", "apply"}:
            raise McpFailure(
                "invalid_action",
                f"Unsupported annotate_draft action: {action!r}.",
                hint="Use `action='plan'` to get task IDs or `action='apply'` to submit a draft.",
            )

        if action == "plan":
            limit_val, limit_clamped = clamp_int(
                args.get("limit", 5),
                minimum=1,
                maximum=20,
                field_name="limit",
            )
            obj_filter_tuple = _string_tuple_arg(args.get("objects"), "objects")
            obj_filter = set(obj_filter_tuple) if obj_filter_tuple else None
            missing_only = bool(args.get("missing_only", True))
            tasks = self._client.annotation.plan_graph(
                graph_name,
                objects=obj_filter,
                limit=limit_val + 1,
                missing_only=missing_only,
            )
            has_more = len(tasks) > limit_val
            returned = tasks[:limit_val]
            return {
                "status": "ok",
                "action": "plan",
                "graph": graph_name,
                "returned_count": len(returned),
                "total_count": len(tasks),
                "truncated": has_more or limit_clamped,
                "tasks": [
                    {
                        "task_id": task.id,
                        "target_id": task.target_id,
                        "mode": task.mode,
                        "field_names": list(task.field_names),
                    }
                    for task in returned
                ],
            }

        proposal = args.get("proposal")
        if not isinstance(proposal, dict):
            raise McpFailure(
                "invalid_proposal",
                "Parameter `proposal` must be a JSON object matching TAREL's "
                "annotation proposal contract.",
                hint="Call `tarel_annotate_draft(graph=..., action='plan')` first to get task IDs.",
            )
        source = _optional_str(args.get("source")) or "mcp-agent"
        result = self._client.annotation.apply(graph_name, proposal, source=source)
        return {
            "status": "ok",
            "action": "apply",
            "graph": graph_name,
            "target_id": result.target_id,
            "state": "draft",
            "provenance_source": source,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _resolve_scope(
        self,
        raw_graph: Any,
        raw_workspace: Any,
    ) -> tuple[str | None, str | None]:
        graph_name = _optional_str(raw_graph)
        ws_name = _optional_str(raw_workspace)
        if graph_name is not None and ws_name is not None:
            raise McpFailure(
                "ambiguous_scope",
                "Specify either `graph` or `workspace`, not both.",
                hint="Pass `graph` for a single graph or `workspace` for a multi-graph workspace.",
            )
        if graph_name is None and ws_name is None:
            if self.config.workspace is not None:
                ws_name = self.config.workspace
            else:
                graphs = self._client.graph.list()
                if len(graphs) == 1:
                    graph_name = graphs[0]
                else:
                    raise McpFailure(
                        "missing_scope",
                        "Provide `graph` or `workspace` (no default workspace configured).",
                        hint=(
                            "Call `tarel_catalog_overview` to inspect available graphs "
                            "and workspaces."
                        ),
                    )
        return graph_name, ws_name


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise McpFailure(
            "invalid_argument",
            f"Parameter `{field_name}` must be a non-empty string.",
        )
    return value.strip()


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value).strip() or None
    return value.strip() or None


def _string_tuple_arg(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        cleaned = value.strip()
        return (cleaned,) if cleaned else ()
    if not isinstance(value, (list, tuple)):
        raise McpFailure(
            "invalid_argument",
            f"Parameter `{field_name}` must be a list of strings.",
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise McpFailure(
                "invalid_argument",
                f"Every entry in `{field_name}` must be a non-empty string.",
            )
        result.append(item.strip())
    return tuple(result)


def _truncate_text(text: str | None, max_len: int) -> str | None:
    if text is None:
        return None
    stripped = text.strip()
    if len(stripped) <= max_len:
        return stripped
    return stripped[: max_len - 1].rstrip() + "…"


def _compact_object_node(node: GraphNode) -> dict[str, Any]:
    annotation = node.annotation
    return {
        "id": node.id,
        "label": node.label,
        "type": node.type,
        "namespace": node.metadata.get("namespace"),
        "primary_key": node.metadata.get("primary_key", []),
        "annotation_state": annotation.state if annotation else None,
        "role": annotation.role if annotation else None,
        "description": _truncate_text(annotation.description if annotation else None, 200),
    }


def _compact_grounding_asset(asset: Any) -> dict[str, Any]:
    node = asset.node
    annotation = node.annotation
    fields_payload = []
    for field_node in asset.fields:
        f_ann = field_node.annotation
        fields_payload.append(
            {
                "name": field_node.label,
                "data_type": field_node.metadata.get("data_type"),
                "nullable": field_node.metadata.get("nullable"),
                "is_primary_key": bool(field_node.metadata.get("is_primary_key", False)),
                "description": (
                    f_ann.description if f_ann else field_node.metadata.get("description")
                ),
                "annotation_state": f_ann.state if f_ann else None,
            }
        )
    payload: dict[str, Any] = {
        "reference": asset.reference,
        "object_id": node.id,
        "label": node.label,
        "type": node.type,
        "namespace": node.metadata.get("namespace"),
        "primary_key": node.metadata.get("primary_key", []),
        "source": asset.source.to_dict(),
        "annotation": (
            {
                "state": annotation.state,
                "role": annotation.role,
                "description": annotation.description,
                "grain": node.metadata.get("grain"),
                "synonyms": list(annotation.synonyms),
                "warnings": list(annotation.warnings),
            }
            if annotation
            else None
        ),
        "fields": fields_payload,
    }
    if node.type == "field":
        payload["field"] = {
            "name": node.label,
            "parent_object_id": node.metadata.get("object_id"),
            "data_type": node.metadata.get("data_type"),
            "nullable": node.metadata.get("nullable"),
            "is_primary_key": bool(node.metadata.get("is_primary_key", False)),
            "description": (
                annotation.description if annotation else node.metadata.get("description")
            ),
            "annotation_state": annotation.state if annotation else None,
        }
    return payload


def _trim_asset_to_budget(asset_dict: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Trim fields list on a single oversized grounding asset so it fits within `max_chars`."""
    trimmed = dict(asset_dict)
    fields = list(trimmed.get("fields", []))
    while fields and len(json.dumps(trimmed, ensure_ascii=False)) > max_chars:
        fields.pop()
        trimmed["fields"] = fields
        trimmed["fields_truncated"] = True
    return trimmed


def _view_and_budget(args: dict[str, Any]) -> tuple[str, dict[str, Any], int | None]:
    """``view`` plus the ``budget_tokens``/``cursor`` keywords for a compact read.

    A compact read always carries a budget (``DEFAULT_BUDGET_TOKENS`` unless given, at most
    ``MAX_BUDGET_TOKENS``); the full view takes none, exactly as the CLI refuses one there.
    The third value is the budget a larger request was clamped to, else ``None``.
    """
    view = str(args.get("view") or "compact").strip().lower()
    if view not in VALID_VIEWS:
        raise McpFailure(
            "invalid_view", f"Unsupported view: {view!r}.",
            hint="Use view='compact' (default) or view='full'.", retryable=True,
        )
    raw_budget, cursor = args.get("budget_tokens"), _optional_str(args.get("cursor"))
    if view == "full":
        if raw_budget is not None or cursor is not None:
            raise McpFailure(
                "invalid_budget_option",
                "`budget_tokens` and `cursor` page the compact view.",
                hint="Drop them, or use view='compact'.", retryable=True,
            )
        return view, {}, None
    budget, clamped = clamp_int(
        DEFAULT_BUDGET_TOKENS if raw_budget is None else raw_budget,
        minimum=MIN_BUDGET_TOKENS,
        maximum=MAX_BUDGET_TOKENS,
        field_name="budget_tokens",
    )
    return view, {"budget_tokens": budget, "cursor": cursor}, budget if clamped else None


def _require_compact(args: dict[str, Any], what: str) -> None:
    if args.get("view") not in (None, "compact") or args.get("budget_tokens") is not None:
        raise McpFailure(
            "invalid_budget_option",
            f"{what[0].upper()}{what[1:]} has only its compact chain view and no budget.",
            hint="Drop `view` and `budget_tokens`.", retryable=True,
        )


def _compact_envelope(payload: dict[str, object], clamped_to: int | None) -> dict[str, Any]:
    """``{"status": "ok"}`` plus exactly the CLI's compact JSON payload."""
    envelope: dict[str, Any] = {"status": "ok", **payload}
    if clamped_to is not None:
        envelope["budget_clamped_to"] = clamped_to
    return envelope
