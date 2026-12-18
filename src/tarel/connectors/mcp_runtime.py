"""Zero-dependency MCP runtime (`tarel.source-mcp.v1`) for TAREL source connectors.

Connectors implement the standard read-only TAREL Python methods (`probe`, `discover_catalog`,
and optionally `sample_rows`, `profile_object`, `probe_relationships`) and expose them over
MCP stdio (stdlib JSON-RPC 2.0) or optional streamable-http via `run_source_mcp_server`.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Sequence
from typing import Any, TextIO, cast

from tarel.connectors.contracts import (
    SOURCE_MCP_PROTOCOL,
    CatalogRequest,
    Connector,
    ConnectorFailure,
    Credential,
    ObjectProfileConnector,
    ObjectProfileRequest,
    ProbeRequest,
    RelationshipPair,
    RelationshipProbeConnector,
    RelationshipProbeRequest,
    SampleRequest,
)
from tarel.connectors.observe_contracts import (
    ObserveCheckConnector,
    ObserveCheckRequest,
    ObserveColumnSpec,
    ObserveMetadataConnector,
    ObserveMetadataRequest,
    ObserveObjectRef,
    ObserveTimeAxis,
    ObserveWindowConnector,
    ObserveWindowRequest,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_PROBE = "tarel_source_probe"
TOOL_DISCOVER_CATALOG = "tarel_source_discover_catalog"
TOOL_SAMPLE_ROWS = "tarel_source_sample_rows"
TOOL_PROFILE_OBJECT = "tarel_source_profile_object"
TOOL_PROBE_RELATIONSHIPS = "tarel_source_probe_relationships"
TOOL_OBSERVE_METADATA = "tarel_source_observe_metadata"
TOOL_OBSERVE_WINDOW = "tarel_source_observe_window"
TOOL_OBSERVE_CHECK = "tarel_source_observe_check"

_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
        "database": {"type": ["string", "null"]},
        "credential": {
            "type": ["object", "null"],
            "properties": {
                "method": {"type": "string"},
                "username": {"type": ["string", "null"]},
                "secret": {"type": ["string", "null"]},
            },
        },
    },
}


class SourceMcpDispatcher:
    """Dispatches `tarel.source-mcp.v1` MCP tool calls to a TAREL Connector instance."""

    def __init__(self, connector: Connector) -> None:
        self.connector = connector
        self.manifest = connector.manifest

    def list_tools(self) -> list[dict[str, Any]]:
        """Return MCP tool definitions matching the connector's declared capabilities."""
        caps = set(self.manifest.capabilities)
        tools: list[dict[str, Any]] = [
            {
                "name": TOOL_PROBE,
                "description": f"Run a bounded read-only probe against {self.manifest.name}.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"target": _TARGET_SCHEMA},
                },
            },
            {
                "name": TOOL_DISCOVER_CATALOG,
                "description": (
                    f"Discover read-only catalog objects and relationships from "
                    f"{self.manifest.name}."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": _TARGET_SCHEMA,
                        "namespace": {"type": ["string", "null"]},
                        "cursor": {"type": ["string", "null"]},
                        "page_size": {"type": ["integer", "null"]},
                    },
                },
            },
        ]
        if "sample_rows" in caps:
            tools.append(
                {
                    "name": TOOL_SAMPLE_ROWS,
                    "description": f"Read a bounded read-only sample from {self.manifest.name}.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "namespace": {"type": "string"},
                            "object_name": {"type": "string"},
                            "limit": {"type": "integer", "default": 3},
                        },
                        "required": ["namespace", "object_name"],
                    },
                }
            )
        if "profile_object" in caps:
            tools.append(
                {
                    "name": TOOL_PROFILE_OBJECT,
                    "description": f"Profile bounded column statistics from {self.manifest.name}.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "namespace": {"type": "string"},
                            "object_name": {"type": "string"},
                            "row_limit": {"type": "integer", "default": 10_000},
                            "small_domain_limit": {"type": "integer", "default": 20},
                            "include_values": {"type": "boolean", "default": False},
                        },
                        "required": ["namespace", "object_name"],
                    },
                }
            )
        if "probe_relationships" in caps:
            tools.append(
                {
                    "name": TOOL_PROBE_RELATIONSHIPS,
                    "description": (
                        f"Probe bounded join overlap profiles in {self.manifest.name}."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "pairs": {"type": "array", "items": {"type": "object"}},
                            "row_limit": {"type": "integer", "default": 10_000},
                        },
                        "required": ["pairs"],
                    },
                }
            )
        if "observe_metadata" in caps:
            tools.append(
                {
                    "name": TOOL_OBSERVE_METADATA,
                    "description": (
                        f"Read zero-scan Stage 1 catalog/manifest/file metadata from "
                        f"{self.manifest.name}."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "objects": {"type": "array", "items": {"type": "object"}},
                        },
                        "required": ["objects"],
                    },
                }
            )
        if "observe_window" in caps:
            tools.append(
                {
                    "name": TOOL_OBSERVE_WINDOW,
                    "description": (
                        f"Compute a bounded Stage 2 aggregate sketch in {self.manifest.name}."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "namespace": {"type": "string"},
                            "object_name": {"type": "string"},
                            "time_axis": {"type": ["object", "null"]},
                            "columns": {"type": "array", "items": {"type": "object"}},
                            "as_of": {"type": "string"},
                            "lookback_days": {"type": "integer", "default": 7},
                            "include_quantiles": {"type": "boolean", "default": True},
                            "allow_small_domains": {"type": "boolean", "default": False},
                            "min_cohort_size": {"type": "integer", "default": 10},
                            "max_columns": {"type": "integer", "default": 24},
                            "timeout_seconds": {"type": "number", "default": 10.0},
                            "max_file_bytes": {"type": ["integer", "null"]},
                        },
                        "required": ["namespace", "object_name", "as_of"],
                    },
                }
            )
        if "observe_check" in caps:
            tools.append(
                {
                    "name": TOOL_OBSERVE_CHECK,
                    "description": (
                        f"Run a Stage 3 typed aggregate conservation/orphan check in "
                        f"{self.manifest.name}."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "target": _TARGET_SCHEMA,
                            "check_kind": {"type": "string"},
                            "namespace": {"type": "string"},
                            "object_name": {"type": "string"},
                            "time_axis": {"type": ["object", "null"]},
                            "measure_field": {"type": ["string", "null"]},
                            "grain": {"type": "string", "default": "total"},
                            "key_field": {"type": ["string", "null"]},
                            "dim_namespace": {"type": ["string", "null"]},
                            "dim_object": {"type": ["string", "null"]},
                            "dim_key_field": {"type": ["string", "null"]},
                            "timeout_seconds": {"type": "number", "default": 10.0},
                        },
                        "required": ["check_kind", "namespace", "object_name"],
                    },
                }
            )
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Execute one `tarel.source-mcp.v1` tool call and return a JSON-serializable dict."""
        args = arguments if isinstance(arguments, dict) else {}
        if name == TOOL_PROBE:
            return self._probe(args)
        if name == TOOL_DISCOVER_CATALOG:
            return self._discover_catalog(args)
        if name == TOOL_SAMPLE_ROWS:
            return self._sample_rows(args)
        if name == TOOL_PROFILE_OBJECT:
            return self._profile_object(args)
        if name == TOOL_PROBE_RELATIONSHIPS:
            return self._probe_relationships(args)
        if name == TOOL_OBSERVE_METADATA:
            return self._observe_metadata(args)
        if name == TOOL_OBSERVE_WINDOW:
            return self._observe_window(args)
        if name == TOOL_OBSERVE_CHECK:
            return self._observe_check(args)
        raise ConnectorFailure("unknown_tool", f"Unknown source MCP tool: {name}")

    def _probe(self, args: dict[str, Any]) -> dict[str, Any]:
        url, database, credential = _extract_target(args)
        result = self.connector.probe(
            ProbeRequest(url=url, database=database, credential=credential)
        )
        payload = result.to_dict()
        payload["contract_version"] = SOURCE_MCP_PROTOCOL
        return payload

    def _discover_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        url, database, credential = _extract_target(args)
        namespace = _optional_str(args.get("namespace"), "namespace")
        cursor = _optional_str(args.get("cursor"), "cursor")
        page_size = _optional_positive_int(args.get("page_size"), "page_size")
        result = self.connector.discover_catalog(
            CatalogRequest(
                url=url,
                database=database,
                namespace=namespace,
                credential=credential,
            )
        )
        payload = result.to_dict()
        if page_size is None:
            payload["next_cursor"] = None
            return payload

        offset = _parse_cursor(cursor)
        objects = payload["objects"]
        assert isinstance(objects, list)
        total = len(objects)
        end = offset + page_size
        payload["objects"] = objects[offset:end]
        # Emit relationships once on the final page so cross-object references validate cleanly.
        if end < total:
            payload["relationships"] = []
            payload["next_cursor"] = str(end)
        else:
            payload["next_cursor"] = None
        return payload

    def _sample_rows(self, args: dict[str, Any]) -> dict[str, Any]:
        if "sample_rows" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support sample_rows.",
            )
        url, database, credential = _extract_target(args)
        namespace = _required_str(args.get("namespace"), "namespace")
        object_name = _required_str(args.get("object_name"), "object_name")
        limit = _int_arg(args.get("limit", 3), "limit")
        result = self.connector.sample_rows(
            SampleRequest(
                url=url,
                database=database,
                namespace=namespace,
                object_name=object_name,
                limit=limit,
                credential=credential,
            )
        )
        return result.to_dict()

    def _profile_object(self, args: dict[str, Any]) -> dict[str, Any]:
        if "profile_object" not in self.manifest.capabilities or not hasattr(
            self.connector, "profile_object"
        ):
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support object profiles.",
            )
        url, database, credential = _extract_target(args)
        namespace = _required_str(args.get("namespace"), "namespace")
        object_name = _required_str(args.get("object_name"), "object_name")
        row_limit = _int_arg(args.get("row_limit", 10_000), "row_limit")
        small_domain_limit = _int_arg(args.get("small_domain_limit", 20), "small_domain_limit")
        include_values = args.get("include_values", False)
        if not isinstance(include_values, bool):
            raise ConnectorFailure("invalid_request", "include_values must be a boolean.")
        profiler = cast(ObjectProfileConnector, self.connector)
        result = profiler.profile_object(
            ObjectProfileRequest(
                url=url,
                database=database,
                namespace=namespace,
                object_name=object_name,
                row_limit=row_limit,
                small_domain_limit=small_domain_limit,
                include_values=include_values,
                credential=credential,
            )
        )
        return result.to_dict()

    def _probe_relationships(self, args: dict[str, Any]) -> dict[str, Any]:
        if "probe_relationships" not in self.manifest.capabilities or not hasattr(
            self.connector, "probe_relationships"
        ):
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support relationship probes.",
            )
        url, database, credential = _extract_target(args)
        raw_pairs = args.get("pairs")
        if not isinstance(raw_pairs, list):
            raise ConnectorFailure("invalid_request", "pairs must be a list of objects.")
        pairs: list[RelationshipPair] = []
        for item in raw_pairs:
            if not isinstance(item, dict):
                raise ConnectorFailure("invalid_request", "Each relationship pair must be a dict.")
            pairs.append(
                RelationshipPair(
                    from_namespace=_required_str(item.get("from_namespace"), "from_namespace"),
                    from_object=_required_str(item.get("from_object"), "from_object"),
                    from_field=_required_str(item.get("from_field"), "from_field"),
                    to_namespace=_required_str(item.get("to_namespace"), "to_namespace"),
                    to_object=_required_str(item.get("to_object"), "to_object"),
                    to_field=_required_str(item.get("to_field"), "to_field"),
                )
            )
        row_limit = _int_arg(args.get("row_limit", 10_000), "row_limit")
        prober = cast(RelationshipProbeConnector, self.connector)
        result = prober.probe_relationships(
            RelationshipProbeRequest(
                url=url,
                database=database,
                pairs=tuple(pairs),
                row_limit=row_limit,
                credential=credential,
            )
        )
        return result.to_dict()

    def _observe_metadata(self, args: dict[str, Any]) -> dict[str, Any]:
        if "observe_metadata" not in self.manifest.capabilities or not hasattr(
            self.connector, "observe_metadata"
        ):
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_metadata.",
            )
        url, database, credential = _extract_target(args)
        raw_objects = args.get("objects")
        if not isinstance(raw_objects, list):
            raise ConnectorFailure("invalid_request", "objects must be a list of objects.")
        objects = tuple(
            ObserveObjectRef.from_dict(item)
            for item in raw_objects
            if isinstance(item, dict)
        )
        if len(objects) != len(raw_objects):
            raise ConnectorFailure("invalid_request", "Each observe object must be a dict.")
        observer = cast(ObserveMetadataConnector, self.connector)
        result = observer.observe_metadata(
            ObserveMetadataRequest(
                url=url,
                database=database,
                objects=objects,
                allow_aggregate_fallback=bool(args.get("allow_aggregate_fallback", False)),
                credential=credential,
            )
        )
        return result.to_dict()

    def _observe_window(self, args: dict[str, Any]) -> dict[str, Any]:
        if "observe_window" not in self.manifest.capabilities or not hasattr(
            self.connector, "observe_window"
        ):
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_window.",
            )
        url, database, credential = _extract_target(args)
        namespace = _required_str(args.get("namespace"), "namespace")
        object_name = _required_str(args.get("object_name"), "object_name")
        as_of = _required_str(args.get("as_of"), "as_of")
        raw_axis = args.get("time_axis")
        time_axis = (
            ObserveTimeAxis.from_dict(raw_axis) if isinstance(raw_axis, dict) else None
        )
        if raw_axis is not None and not isinstance(raw_axis, dict):
            raise ConnectorFailure("invalid_request", "time_axis must be an object or null.")
        raw_cols = args.get("columns", [])
        if not isinstance(raw_cols, list):
            raise ConnectorFailure("invalid_request", "columns must be a list.")
        columns = tuple(
            ObserveColumnSpec.from_dict(item)
            for item in raw_cols
            if isinstance(item, dict)
        )
        if len(columns) != len(raw_cols):
            raise ConnectorFailure("invalid_request", "Each column spec must be an object.")
        include_quantiles = args.get("include_quantiles", True)
        allow_small_domains = args.get("allow_small_domains", False)
        if not isinstance(include_quantiles, bool) or not isinstance(allow_small_domains, bool):
            raise ConnectorFailure("invalid_request", "Boolean flags must be booleans.")
        raw_timeout = args.get("timeout_seconds", 10.0)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ConnectorFailure("invalid_request", "timeout_seconds must be a number.")
        max_file_bytes = _optional_positive_int(args.get("max_file_bytes"), "max_file_bytes")
        raw_expected = args.get("expected_headers")
        expected_headers = (
            tuple(str(item) for item in raw_expected if isinstance(item, str))
            if isinstance(raw_expected, list)
            else ()
        )
        observer = cast(ObserveWindowConnector, self.connector)
        result = observer.observe_window(
            ObserveWindowRequest(
                url=url,
                database=database,
                namespace=namespace,
                object_name=object_name,
                time_axis=time_axis,
                columns=columns,
                as_of=as_of,
                lookback_days=_int_arg(args.get("lookback_days", 7), "lookback_days"),
                include_quantiles=include_quantiles,
                allow_small_domains=allow_small_domains,
                min_cohort_size=_int_arg(args.get("min_cohort_size", 10), "min_cohort_size"),
                max_columns=_int_arg(args.get("max_columns", 24), "max_columns"),
                timeout_seconds=float(raw_timeout),
                max_file_bytes=max_file_bytes,
                expected_headers=expected_headers,
                credential=credential,
            )
        )
        return result.to_dict()

    def _observe_check(self, args: dict[str, Any]) -> dict[str, Any]:
        if "observe_check" not in self.manifest.capabilities or not hasattr(
            self.connector, "observe_check"
        ):
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_check.",
            )
        url, database, credential = _extract_target(args)
        raw_axis = args.get("time_axis")
        time_axis = ObserveTimeAxis.from_dict(raw_axis) if isinstance(raw_axis, dict) else None
        raw_timeout = args.get("timeout_seconds", 10.0)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ConnectorFailure("invalid_request", "timeout_seconds must be a number.")
        checker = cast(ObserveCheckConnector, self.connector)
        result = checker.observe_check(
            ObserveCheckRequest(
                url=url,
                database=database,
                check_kind=_required_str(args.get("check_kind"), "check_kind"),
                namespace=_required_str(args.get("namespace"), "namespace"),
                object_name=_required_str(args.get("object_name"), "object_name"),
                time_axis=time_axis,
                measure_field=_optional_str(args.get("measure_field"), "measure_field"),
                grain=_optional_str(args.get("grain"), "grain") or "total",
                key_field=_optional_str(args.get("key_field"), "key_field"),
                dim_namespace=_optional_str(args.get("dim_namespace"), "dim_namespace"),
                dim_object=_optional_str(args.get("dim_object"), "dim_object"),
                dim_key_field=_optional_str(args.get("dim_key_field"), "dim_key_field"),
                timeout_seconds=float(raw_timeout),
                credential=credential,
            )
        )
        return result.to_dict()


def handle_jsonrpc_request(
    request: dict[str, Any],
    dispatcher: SourceMcpDispatcher,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message; returns None for notifications."""
    req_id = request.get("id")
    method = request.get("method")
    raw_params = request.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        client_version = params.get("protocolVersion")
        protocol_version = (
            client_version
            if isinstance(client_version, str) and client_version
            else MCP_PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": f"tarel-mcp-{dispatcher.manifest.name}",
                    "version": dispatcher.manifest.version,
                },
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": dispatcher.list_tools()},
        }
    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "Tool name must be a non-empty string.")
        try:
            payload = dispatcher.call_tool(tool_name, tool_args)
            is_error = False
        except ConnectorFailure as exc:
            payload = {
                "status": "error",
                "code": exc.code,
                "message": str(exc),
                "hint": exc.hint,
            }
            is_error = True
        except Exception:
            payload = {
                "status": "error",
                "code": "source_failed",
                "message": f"Source connector {dispatcher.manifest.name} failed unexpectedly.",
                "hint": None,
            }
            is_error = True
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    }
                ],
                "isError": is_error,
            },
        }
    if req_id is None:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def run_stdio_loop(
    dispatcher: SourceMcpDispatcher,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Run the zero-dependency newline-delimited JSON-RPC 2.0 stdio loop."""
    reader = stdin or sys.stdin
    writer = stdout or sys.stdout
    for raw_line in reader:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response: dict[str, Any] | None = _jsonrpc_error(None, -32700, "Parse error.")
        else:
            if not isinstance(message, dict):
                response = _jsonrpc_error(None, -32600, "Invalid JSON-RPC request object.")
            else:
                response = handle_jsonrpc_request(message, dispatcher)
        if response is not None:
            writer.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            writer.flush()


def run_source_mcp_server(
    connector: Connector,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8780,
) -> None:
    """Serve a TAREL Connector over MCP (`stdio` zero-dep, or optional `streamable-http`)."""
    dispatcher = SourceMcpDispatcher(connector)
    if transport == "stdio":
        run_stdio_loop(dispatcher)
        return
    if transport == "streamable-http":
        _run_streamable_http(dispatcher, host=host, port=port)
        return
    raise ConnectorFailure("invalid_config", f"Unsupported MCP server transport: {transport}")


def serve_connector_cli(connector: Connector, argv: Sequence[str] | None = None) -> None:
    """Standard CLI entrypoint for `tarel-mcp-<name>` source connector binaries."""
    parser = argparse.ArgumentParser(
        prog=f"tarel-mcp-{connector.manifest.name}",
        description=f"TAREL read-only source MCP server ({SOURCE_MCP_PROTOCOL}).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for streamable-http.")
    parser.add_argument("--port", type=int, default=8780, help="Bind port for streamable-http.")
    args = parser.parse_args(argv)
    run_source_mcp_server(connector, transport=args.transport, host=args.host, port=args.port)


def _run_streamable_http(dispatcher: SourceMcpDispatcher, *, host: str, port: int) -> None:
    server_cls = _import_mcp_server_class()
    server = server_cls(f"tarel-mcp-{dispatcher.manifest.name}")
    caps = set(dispatcher.manifest.capabilities)

    def _call(tool_name: str, args: dict[str, Any]) -> str:
        try:
            payload = dispatcher.call_tool(tool_name, args)
        except ConnectorFailure as exc:
            payload = {
                "status": "error",
                "code": exc.code,
                "message": str(exc),
                "hint": exc.hint,
            }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    @server.tool(name=TOOL_PROBE)
    def tarel_source_probe(target: dict[str, Any] | None = None) -> str:
        return _call(TOOL_PROBE, {"target": target or {}})

    @server.tool(name=TOOL_DISCOVER_CATALOG)
    def tarel_source_discover_catalog(
        target: dict[str, Any] | None = None,
        namespace: str | None = None,
        cursor: str | None = None,
        page_size: int | None = None,
    ) -> str:
        return _call(
            TOOL_DISCOVER_CATALOG,
            {
                "target": target or {},
                "namespace": namespace,
                "cursor": cursor,
                "page_size": page_size,
            },
        )

    if "sample_rows" in caps:

        @server.tool(name=TOOL_SAMPLE_ROWS)
        def tarel_source_sample_rows(
            namespace: str,
            object_name: str,
            limit: int = 3,
            target: dict[str, Any] | None = None,
        ) -> str:
            return _call(
                TOOL_SAMPLE_ROWS,
                {
                    "target": target or {},
                    "namespace": namespace,
                    "object_name": object_name,
                    "limit": limit,
                },
            )

    if "profile_object" in caps:

        @server.tool(name=TOOL_PROFILE_OBJECT)
        def tarel_source_profile_object(
            namespace: str,
            object_name: str,
            row_limit: int = 10_000,
            small_domain_limit: int = 20,
            include_values: bool = False,
            target: dict[str, Any] | None = None,
        ) -> str:
            return _call(
                TOOL_PROFILE_OBJECT,
                {
                    "target": target or {},
                    "namespace": namespace,
                    "object_name": object_name,
                    "row_limit": row_limit,
                    "small_domain_limit": small_domain_limit,
                    "include_values": include_values,
                },
            )

    if "probe_relationships" in caps:

        @server.tool(name=TOOL_PROBE_RELATIONSHIPS)
        def tarel_source_probe_relationships(
            pairs: list[dict[str, Any]],
            row_limit: int = 10_000,
            target: dict[str, Any] | None = None,
        ) -> str:
            return _call(
                TOOL_PROBE_RELATIONSHIPS,
                {"target": target or {}, "pairs": pairs, "row_limit": row_limit},
            )

    if "observe_metadata" in caps:

        @server.tool(name=TOOL_OBSERVE_METADATA)
        def tarel_source_observe_metadata(
            objects: list[dict[str, Any]],
            target: dict[str, Any] | None = None,
        ) -> str:
            return _call(TOOL_OBSERVE_METADATA, {"target": target or {}, "objects": objects})

    if "observe_window" in caps:

        @server.tool(name=TOOL_OBSERVE_WINDOW)
        def tarel_source_observe_window(
            namespace: str,
            object_name: str,
            as_of: str,
            time_axis: dict[str, Any] | None = None,
            columns: list[dict[str, Any]] | None = None,
            lookback_days: int = 7,
            include_quantiles: bool = True,
            allow_small_domains: bool = False,
            min_cohort_size: int = 10,
            max_columns: int = 24,
            timeout_seconds: float = 10.0,
            max_file_bytes: int | None = None,
            target: dict[str, Any] | None = None,
        ) -> str:
            return _call(
                TOOL_OBSERVE_WINDOW,
                {
                    "target": target or {},
                    "namespace": namespace,
                    "object_name": object_name,
                    "as_of": as_of,
                    "time_axis": time_axis,
                    "columns": columns or [],
                    "lookback_days": lookback_days,
                    "include_quantiles": include_quantiles,
                    "allow_small_domains": allow_small_domains,
                    "min_cohort_size": min_cohort_size,
                    "max_columns": max_columns,
                    "timeout_seconds": timeout_seconds,
                    "max_file_bytes": max_file_bytes,
                },
            )

    settings = getattr(server, "settings", None)
    if settings is not None:
        if hasattr(settings, "host"):
            settings.host = host
        if hasattr(settings, "port"):
            settings.port = port
    server.run(transport="streamable-http")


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
    raise ConnectorFailure(
        "missing_dependency",
        "The optional `mcp` package is required for streamable-http source MCP servers.",
        hint="Install with `pip install 'tarel[mcp]'`.",
    )


def _extract_target(args: dict[str, Any]) -> tuple[str, str | None, Credential | None]:
    raw_target = args.get("target")
    target = raw_target if isinstance(raw_target, dict) else {}
    url = target.get("url")
    if url is None:
        url = ""
    if not isinstance(url, str):
        raise ConnectorFailure("invalid_request", "target.url must be a string.")
    database = _optional_str(target.get("database"), "target.database")
    raw_cred = target.get("credential")
    credential: Credential | None = None
    if raw_cred is not None:
        if not isinstance(raw_cred, dict):
            raise ConnectorFailure("invalid_request", "target.credential must be an object.")
        method = _required_str(raw_cred.get("method"), "target.credential.method")
        username = _optional_str(raw_cred.get("username"), "target.credential.username")
        secret = raw_cred.get("secret")
        if secret is not None and not isinstance(secret, str):
            raise ConnectorFailure("invalid_request", "target.credential.secret must be a string.")
        credential = Credential(method=method, username=username, secret=secret)
    return url, database, credential


def _required_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConnectorFailure("invalid_request", f"{label} must be a non-empty string.")
    return value


def _optional_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConnectorFailure("invalid_request", f"{label} must be a string or null.")
    stripped = value.strip()
    return stripped or None


def _int_arg(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConnectorFailure("invalid_request", f"{label} must be an integer.")
    return value


def _optional_positive_int(value: object, label: str) -> int | None:
    if value is None:
        return None
    parsed = _int_arg(value, label)
    if parsed < 1:
        raise ConnectorFailure("invalid_request", f"{label} must be >= 1.")
    return parsed


def _parse_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        offset = int(cursor)
    except ValueError as exc:
        raise ConnectorFailure("invalid_request", f"Invalid pagination cursor: {cursor}") from exc
    if offset < 0:
        raise ConnectorFailure("invalid_request", f"Invalid pagination cursor: {cursor}")
    return offset


def _jsonrpc_error(req_id: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }
