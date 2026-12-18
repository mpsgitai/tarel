"""Host-side MCP client bridge for `tarel.source-mcp.v1` source connectors.

Supports zero-dependency JSON-RPC 2.0 over `stdio` (with session reuse across multiple calls)
and optional remote `streamable-http` endpoints via `tarel[mcp]`.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from typing import Any

from tarel.connectors.catalog import catalog_result_from_dict, validate_catalog_result
from tarel.connectors.contracts import (
    CatalogRequest,
    CatalogResult,
    ColumnProfile,
    ConnectorFailure,
    ConnectorManifest,
    Credential,
    McpEndpointConfig,
    ObjectProfileRequest,
    ObjectProfileResult,
    ProbeRequest,
    ProbeResult,
    RelationshipPair,
    RelationshipPairProfile,
    RelationshipProbeRequest,
    RelationshipProbeResult,
    SampleRequest,
    SampleResult,
    ValueCount,
)
from tarel.connectors.mcp_runtime import (
    MCP_PROTOCOL_VERSION,
    TOOL_DISCOVER_CATALOG,
    TOOL_OBSERVE_CHECK,
    TOOL_OBSERVE_METADATA,
    TOOL_OBSERVE_WINDOW,
    TOOL_PROBE,
    TOOL_PROBE_RELATIONSHIPS,
    TOOL_PROFILE_OBJECT,
    TOOL_SAMPLE_ROWS,
)
from tarel.connectors.observe_contracts import (
    ObserveCheckRequest,
    ObserveCheckResult,
    ObserveMetadataRequest,
    ObserveMetadataResult,
    ObserveWindowRequest,
    ObserveWindowResult,
)

PYTHON_COMMAND_TOKEN = "__python__"


def resolve_mcp_command(command: tuple[str, ...]) -> tuple[str, ...]:
    """Expand `__python__` in a trusted manifest command to the active Python interpreter."""
    if not command:
        raise ConnectorFailure("invalid_manifest", "MCP connector manifest has empty mcp_command.")
    first = sys.executable if command[0] == PYTHON_COMMAND_TOKEN else command[0]
    return (first, *command[1:])


def is_mcp_command_available(command: tuple[str, ...]) -> bool:
    """Check whether a manifest's MCP server command is resolvable without executing it."""
    if not command:
        return False
    if command[0] == PYTHON_COMMAND_TOKEN:
        return bool(sys.executable)
    return shutil.which(command[0]) is not None or Path(command[0]).is_file()


class _StdioMcpSession:
    """Persistent JSON-RPC 2.0 stdio session to one trusted `tarel.source-mcp.v1` subprocess."""

    def __init__(self, command: tuple[str, ...], *, timeout_seconds: float) -> None:
        self._command = command
        self._timeout = timeout_seconds
        self._process: subprocess.Popen[str] | None = None
        self._next_id = 0

    def start(self) -> None:
        env = os.environ.copy()
        # Propagate current sys.path so editable / test-injected connector packages resolve cleanly.
        existing_pythonpath = env.get("PYTHONPATH", "")
        path_entries = [entry for entry in sys.path if entry]
        if existing_pythonpath:
            path_entries.append(existing_pythonpath)
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path_entries))
        try:
            self._process = subprocess.Popen(
                list(self._command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
        except OSError as exc:
            raise ConnectorFailure(
                "mcp_start_failed",
                f"Could not start MCP connector server: {self._command[0]}",
            ) from exc
        self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "tarel-host", "version": "1"},
            },
        )
        self._notify("notifications/initialized", {})

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._request("tools/call", {"name": tool_name, "arguments": arguments})
        return _extract_tool_payload(result, tool_name)

    def close(self) -> None:
        proc = self._process
        self._process = None
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        finally:
            if proc.stdout is not None and not proc.stdout.closed:
                proc.stdout.close()
            if proc.stderr is not None and not proc.stderr.closed:
                proc.stderr.close()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        proc = self._require_process()
        assert proc.stdin is not None
        payload = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise ConnectorFailure(
                "mcp_io_failed", "MCP connector stdin closed unexpectedly."
            ) from exc

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        proc = self._require_process()
        assert proc.stdin is not None and proc.stdout is not None
        self._next_id += 1
        req_id = self._next_id
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise ConnectorFailure(
                "mcp_io_failed", "MCP connector stdin closed unexpectedly."
            ) from exc

        while True:
            line = proc.stdout.readline()
            if not line:
                stderr_hint = _read_bounded_stderr(proc)
                raise ConnectorFailure(
                    "mcp_eof",
                    "MCP connector server exited before returning a response.",
                    hint=stderr_hint,
                )
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConnectorFailure(
                    "invalid_mcp_response",
                    "MCP connector server returned non-JSON output.",
                ) from exc
            if not isinstance(message, dict):
                raise ConnectorFailure(
                    "invalid_mcp_response",
                    "MCP connector server returned a malformed JSON-RPC frame.",
                )
            if message.get("id") != req_id:
                continue
            if "error" in message and isinstance(message["error"], dict):
                err = message["error"]
                raise ConnectorFailure(
                    "mcp_rpc_error",
                    str(err.get("message") or "MCP JSON-RPC error."),
                )
            result = message.get("result")
            if not isinstance(result, dict):
                raise ConnectorFailure(
                    "invalid_mcp_response",
                    "MCP JSON-RPC response is missing a result object.",
                )
            return result

    def _require_process(self) -> subprocess.Popen[str]:
        if self._process is None:
            raise ConnectorFailure("mcp_not_started", "MCP stdio session is not started.")
        return self._process


class McpSourceBridge:
    """Host connector implementation bridging TAREL calls to a `tarel.source-mcp.v1` server."""

    def __init__(
        self,
        manifest: ConnectorManifest,
        *,
        endpoint_config: McpEndpointConfig | None = None,
    ) -> None:
        self.manifest = manifest
        self._endpoint = endpoint_config or McpEndpointConfig()
        self._active_session: _StdioMcpSession | None = None

    @contextmanager
    def session(self) -> Iterator[McpSourceBridge]:
        """Reuse one MCP subprocess session across multiple calls in a use case."""
        if self._endpoint.transport != "stdio" or self._active_session is not None:
            yield self
            return
        stdio = _StdioMcpSession(
            resolve_mcp_command(self.manifest.mcp_command),
            timeout_seconds=self._endpoint.timeout_seconds,
        )
        stdio.start()
        self._active_session = stdio
        try:
            yield self
        finally:
            self._active_session = None
            stdio.close()

    def probe(self, request: ProbeRequest) -> ProbeResult:
        payload = self._call_tool(
            TOOL_PROBE,
            {"target": _target_dict(request.url, request.database, request.credential)},
        )
        return _probe_result_from_dict(payload)

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        with self.session():
            target = _target_dict(request.url, request.database, request.credential)
            cursor: str | None = None
            all_objects: list[dict[str, Any]] = []
            all_relationships: list[dict[str, Any]] = []
            base_payload: dict[str, Any] | None = None
            seen_cursors: set[str] = set()

            while True:
                args: dict[str, Any] = {"target": target, "namespace": request.namespace}
                if cursor is not None:
                    args["cursor"] = cursor
                page = self._call_tool(TOOL_DISCOVER_CATALOG, args)
                next_cursor = page.pop("next_cursor", None)
                if base_payload is None:
                    base_payload = dict(page)
                page_objects = page.get("objects")
                page_relationships = page.get("relationships")
                if not isinstance(page_objects, list) or not isinstance(page_relationships, list):
                    raise ConnectorFailure(
                        "invalid_catalog",
                        "MCP discover_catalog response must contain objects and relationships.",
                    )
                all_objects.extend(page_objects)
                all_relationships.extend(page_relationships)
                if not next_cursor:
                    break
                if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                    raise ConnectorFailure(
                        "invalid_mcp_response",
                        "MCP discover_catalog returned an invalid or repeating pagination cursor.",
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor

            assert base_payload is not None
            base_payload["objects"] = all_objects
            base_payload["relationships"] = all_relationships
            result = catalog_result_from_dict(base_payload)
            validate_catalog_result(result)
            return result

    def sample_rows(self, request: SampleRequest) -> SampleResult:
        if "sample_rows" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support sample_rows.",
            )
        payload = self._call_tool(
            TOOL_SAMPLE_ROWS,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "namespace": request.namespace,
                "object_name": request.object_name,
                "limit": request.limit,
            },
        )
        return _sample_result_from_dict(payload)

    def profile_object(self, request: ObjectProfileRequest) -> ObjectProfileResult:
        if "profile_object" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support object profiles.",
            )
        payload = self._call_tool(
            TOOL_PROFILE_OBJECT,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "namespace": request.namespace,
                "object_name": request.object_name,
                "row_limit": request.row_limit,
                "small_domain_limit": request.small_domain_limit,
                "include_values": request.include_values,
            },
        )
        return _object_profile_result_from_dict(payload)

    def probe_relationships(self, request: RelationshipProbeRequest) -> RelationshipProbeResult:
        if "probe_relationships" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support relationship probes.",
            )
        payload = self._call_tool(
            TOOL_PROBE_RELATIONSHIPS,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "pairs": [pair.to_dict() for pair in request.pairs],
                "row_limit": request.row_limit,
            },
        )
        return _relationship_probe_result_from_dict(payload)

    def observe_metadata(self, request: ObserveMetadataRequest) -> ObserveMetadataResult:
        if "observe_metadata" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_metadata.",
            )
        payload = self._call_tool(
            TOOL_OBSERVE_METADATA,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "objects": [item.to_dict() for item in request.objects],
                "allow_aggregate_fallback": request.allow_aggregate_fallback,
            },
        )
        return ObserveMetadataResult.from_dict(payload)

    def observe_window(self, request: ObserveWindowRequest) -> ObserveWindowResult:
        if "observe_window" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_window.",
            )
        payload = self._call_tool(
            TOOL_OBSERVE_WINDOW,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "namespace": request.namespace,
                "object_name": request.object_name,
                "time_axis": request.time_axis.to_dict() if request.time_axis else None,
                "columns": [item.to_dict() for item in request.columns],
                "as_of": request.as_of,
                "lookback_days": request.lookback_days,
                "include_quantiles": request.include_quantiles,
                "allow_small_domains": request.allow_small_domains,
                "min_cohort_size": request.min_cohort_size,
                "max_columns": request.max_columns,
                "timeout_seconds": request.timeout_seconds,
                "max_file_bytes": request.max_file_bytes,
                "expected_headers": list(request.expected_headers),
            },
        )
        return ObserveWindowResult.from_dict(payload)

    def observe_check(self, request: ObserveCheckRequest) -> ObserveCheckResult:
        if "observe_check" not in self.manifest.capabilities:
            raise ConnectorFailure(
                "unsupported_capability",
                f"Connector {self.manifest.name} does not support observe_check.",
            )
        payload = self._call_tool(
            TOOL_OBSERVE_CHECK,
            {
                "target": _target_dict(request.url, request.database, request.credential),
                "check_kind": request.check_kind,
                "namespace": request.namespace,
                "object_name": request.object_name,
                "time_axis": request.time_axis.to_dict() if request.time_axis else None,
                "measure_field": request.measure_field,
                "grain": request.grain,
                "key_field": request.key_field,
                "dim_namespace": request.dim_namespace,
                "dim_object": request.dim_object,
                "dim_key_field": request.dim_key_field,
                "timeout_seconds": request.timeout_seconds,
            },
        )
        return ObserveCheckResult.from_dict(payload)

    def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._endpoint.transport == "streamable-http":
            return _call_streamable_http_tool(self._endpoint, tool_name, arguments)
        if self._active_session is not None:
            return self._active_session.call_tool(tool_name, arguments)
        with self.session():
            assert self._active_session is not None
            return self._active_session.call_tool(tool_name, arguments)


def _call_streamable_http_tool(
    endpoint: McpEndpointConfig,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    assert endpoint.endpoint is not None
    try:
        return asyncio.run(
            asyncio.wait_for(
                _call_streamable_http_async(endpoint, tool_name, arguments),
                timeout=endpoint.timeout_seconds,
            )
        )
    except ConnectorFailure:
        raise
    except TimeoutError as exc:
        raise ConnectorFailure(
            "mcp_timeout",
            f"Remote MCP connector timed out after {endpoint.timeout_seconds}s "
            f"calling {tool_name}.",
        ) from exc
    except Exception as exc:
        raise ConnectorFailure(
            "source_failed",
            f"Remote MCP connector call `{tool_name}` failed.",
        ) from exc


async def _call_streamable_http_async(
    endpoint: McpEndpointConfig,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    try:
        from mcp import ClientSession

        http_mod = importlib.import_module("mcp.client.streamable_http")
    except ImportError as exc:
        raise ConnectorFailure(
            "missing_dependency",
            "Remote streamable-http MCP connectors require `tarel[mcp]`.",
            hint="Install with `pip install 'tarel[mcp]'`.",
        ) from exc

    http_client_fn = getattr(http_mod, "streamable_http_client", None) or getattr(
        http_mod, "streamablehttp_client", None
    )
    if http_client_fn is None:
        raise ConnectorFailure(
            "missing_dependency",
            "Installed `mcp` package does not provide a streamable-http client.",
        )

    headers = {"Authorization": endpoint.auth_header} if endpoint.auth_header else {}
    assert endpoint.endpoint is not None
    async with AsyncExitStack() as stack:
        kwargs: dict[str, Any] = {}
        params = inspect.signature(http_client_fn).parameters
        if headers:
            if "headers" in params:
                kwargs["headers"] = headers
            elif "http_client" in params:
                httpx = importlib.import_module("httpx")

                client = await stack.enter_async_context(
                    httpx.AsyncClient(headers=headers, timeout=endpoint.timeout_seconds)
                )
                kwargs["http_client"] = client
        transport_tuple = await stack.enter_async_context(
            http_client_fn(endpoint.endpoint, **kwargs)
        )
        read, write = transport_tuple[0], transport_tuple[1]
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        result = await session.call_tool(tool_name, arguments)
        return _extract_sdk_tool_payload(result, tool_name)


def _target_dict(
    url: str,
    database: str | None,
    credential: Credential | None,
) -> dict[str, Any]:
    target: dict[str, Any] = {"url": url, "database": database}
    if credential is not None:
        target["credential"] = {
            "method": credential.method,
            "username": credential.username,
            "secret": credential.secret,
        }
    return target


def _extract_tool_payload(result: dict[str, Any], tool_name: str) -> dict[str, Any]:
    content = result.get("content")
    if not isinstance(content, list) or not content:
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` returned an empty content array.",
        )
    first = content[0]
    if not isinstance(first, dict) or not isinstance(first.get("text"), str):
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` did not return JSON text content.",
        )
    try:
        payload = json.loads(first["text"])
    except json.JSONDecodeError as exc:
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` returned invalid JSON.",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` payload must be a JSON object.",
        )
    if result.get("isError") or payload.get("status") == "error":
        raise ConnectorFailure(
            str(payload.get("code") or "source_failed"),
            str(payload.get("message") or f"MCP tool `{tool_name}` failed."),
            hint=str(payload["hint"]) if payload.get("hint") else None,
        )
    return payload


def _extract_sdk_tool_payload(result: Any, tool_name: str) -> dict[str, Any]:
    content = getattr(result, "content", None)
    if not isinstance(content, list) or not content:
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` returned an empty content array.",
        )
    text = getattr(content[0], "text", None)
    if not isinstance(text, str):
        raise ConnectorFailure(
            "invalid_mcp_response",
            f"MCP tool `{tool_name}` did not return JSON text content.",
        )
    return _extract_tool_payload(
        {
            "content": [{"type": "text", "text": text}],
            "isError": bool(getattr(result, "isError", False)),
        },
        tool_name,
    )


def _read_bounded_stderr(proc: subprocess.Popen[str]) -> str | None:
    if proc.stderr is None or proc.stderr.closed:
        return None
    try:
        text = proc.stderr.read(512).strip()
    except OSError:
        return None
    return text or None


def _probe_result_from_dict(data: dict[str, Any]) -> ProbeResult:
    try:
        return ProbeResult(
            connector=str(data["connector"]),
            source_type=str(data["source_type"]),
            server_name=str(data["server_name"]) if data.get("server_name") is not None else None,
            database_name=str(data["database_name"]),
            product_version=(
                str(data["product_version"]) if data.get("product_version") is not None else None
            ),
            product_level=(
                str(data["product_level"]) if data.get("product_level") is not None else None
            ),
            edition=str(data["edition"]) if data.get("edition") is not None else None,
            capabilities=tuple(str(item) for item in data["capabilities"]),
            read_only=bool(data.get("read_only", True)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConnectorFailure(
            "invalid_mcp_response", "MCP probe response is missing required fields."
        ) from exc


def _sample_result_from_dict(data: dict[str, Any]) -> SampleResult:
    try:
        return SampleResult(
            connector=str(data["connector"]),
            catalog=str(data["catalog"]),
            namespace=str(data["namespace"]),
            object_name=str(data["object_name"]),
            selected_fields=tuple(str(item) for item in data["selected_fields"]),
            omitted_fields=tuple(str(item) for item in data["omitted_fields"]),
            ordered_by=tuple(str(item) for item in data["ordered_by"]),
            rows=tuple(dict(row) for row in data["rows"]),
            truncated_values=bool(data["truncated_values"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConnectorFailure(
            "invalid_mcp_response", "MCP sample_rows response is missing required fields."
        ) from exc


def _object_profile_result_from_dict(data: dict[str, Any]) -> ObjectProfileResult:
    try:
        columns = tuple(
            ColumnProfile(
                name=str(col["name"]),
                data_type=str(col["data_type"]),
                status=str(col["status"]),
                reason=str(col["reason"]) if col.get("reason") is not None else None,
                non_null_count=col.get("non_null_count"),
                null_count=col.get("null_count"),
                distinct_count=col.get("distinct_count"),
                min_value=col.get("min_value"),
                max_value=col.get("max_value"),
                min_length=col.get("min_length"),
                max_length=col.get("max_length"),
                values=tuple(
                    ValueCount(value=item["value"], count=int(item["count"]))
                    for item in col.get("values", ())
                ),
                values_complete=bool(col.get("values_complete", False)),
            )
            for col in data["columns"]
        )
        return ObjectProfileResult(
            connector=str(data["connector"]),
            catalog=str(data["catalog"]),
            namespace=str(data["namespace"]),
            object_name=str(data["object_name"]),
            row_limit=int(data["row_limit"]),
            rows_profiled=int(data["rows_profiled"]),
            complete=bool(data["complete"]),
            ordered_by=tuple(str(item) for item in data["ordered_by"]),
            columns=columns,
            includes_values=bool(data["includes_values"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConnectorFailure(
            "invalid_mcp_response", "MCP profile_object response is missing required fields."
        ) from exc


def _relationship_probe_result_from_dict(data: dict[str, Any]) -> RelationshipProbeResult:
    try:
        profiles = tuple(
            RelationshipPairProfile(
                pair=RelationshipPair(
                    from_namespace=str(item["pair"]["from_namespace"]),
                    from_object=str(item["pair"]["from_object"]),
                    from_field=str(item["pair"]["from_field"]),
                    to_namespace=str(item["pair"]["to_namespace"]),
                    to_object=str(item["pair"]["to_object"]),
                    to_field=str(item["pair"]["to_field"]),
                ),
                source_non_null_count=int(item["source_non_null_count"]),
                source_distinct_count=int(item["source_distinct_count"]),
                target_non_null_count=int(item["target_non_null_count"]),
                target_distinct_count=int(item["target_distinct_count"]),
                overlap_count=int(item["overlap_count"]),
                profile_row_limit=int(item["profile_row_limit"]),
            )
            for item in data["profiles"]
        )
        return RelationshipProbeResult(
            connector=str(data["connector"]),
            catalog=str(data["catalog"]),
            profiles=profiles,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConnectorFailure(
            "invalid_mcp_response",
            "MCP probe_relationships response is missing required fields.",
        ) from exc
