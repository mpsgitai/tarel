"""Comprehensive tests for TAREL v2 MCP source connectors (`tarel.source-mcp.v1`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tarel.cli import main
from tarel.connectors.application import configured_connector
from tarel.connectors.contracts import (
    SOURCE_MCP_PROTOCOL,
    CatalogRequest,
    ConnectorFailure,
    ConnectorManifest,
    ObjectProfileRequest,
    ProbeRequest,
    RelationshipPair,
    RelationshipProbeRequest,
    SampleRequest,
)
from tarel.connectors.host import check_connector, load_connector, load_manifest
from tarel.connectors.mcp_bridge import McpSourceBridge
from tarel.connectors.mcp_runtime import (
    TOOL_DISCOVER_CATALOG,
    TOOL_OBSERVE_CHECK,
    TOOL_OBSERVE_METADATA,
    TOOL_OBSERVE_WINDOW,
    TOOL_PROBE,
    TOOL_PROBE_RELATIONSHIPS,
    TOOL_PROFILE_OBJECT,
    TOOL_SAMPLE_ROWS,
    SourceMcpDispatcher,
    handle_jsonrpc_request,
    run_stdio_loop,
)
from tarel.connectors.sqlite.connector import create_connector as create_sqlite_connector
from tarel.demo import create_retail_demo


class McpSourceManifestTests(TestCase):
    def test_builtin_manifests_use_v2_mcp_contract(self) -> None:
        for name in ("files", "sqlite", "sqlserver"):
            manifest = load_manifest(name)
            self.assertEqual(manifest.contract_version, 2)
            self.assertEqual(manifest.transport, "mcp")
            self.assertEqual(manifest.mcp_protocol, SOURCE_MCP_PROTOCOL)
            self.assertTrue(manifest.mcp_command)
            self.assertIn("stdio", manifest.mcp_transports)

        check = check_connector("sqlite")
        self.assertTrue(check.available)
        payload = check.to_dict()
        self.assertEqual(payload["transport"], "mcp")
        self.assertEqual(payload["mcp_protocol"], SOURCE_MCP_PROTOCOL)

    def test_v2_manifest_rejects_missing_mcp_command_or_wrong_protocol(self) -> None:
        base = {
            "connector": {
                "contract_version": 2,
                "name": "acme",
                "version": "0.1.0",
                "source_type": "acme",
                "transport": "mcp",
                "mcp_protocol": SOURCE_MCP_PROTOCOL,
                "mcp_command": ["tarel-mcp-acme"],
                "entrypoint": "acme.connector:create_connector",
                "extra": "acme",
                "capabilities": ["probe", "discover_catalog"],
                "dependencies": [],
                "permissions": ["read"],
            }
        }
        valid = ConnectorManifest.from_mapping(base)
        self.assertEqual(valid.mcp_command, ("tarel-mcp-acme",))

        no_cmd = {"connector": {**base["connector"], "mcp_command": []}}
        with self.assertRaises(ConnectorFailure) as raised:
            ConnectorManifest.from_mapping(no_cmd)
        self.assertEqual(raised.exception.code, "invalid_manifest")

        bad_proto = {"connector": {**base["connector"], "mcp_protocol": "wrong.v1"}}
        with self.assertRaises(ConnectorFailure) as raised:
            ConnectorManifest.from_mapping(bad_proto)
        self.assertEqual(raised.exception.code, "unsupported_contract")

        bad_perm = {"connector": {**base["connector"], "permissions": ["read", "write"]}}
        with self.assertRaises(ConnectorFailure) as raised:
            ConnectorManifest.from_mapping(bad_perm)
        self.assertEqual(raised.exception.code, "unsafe_manifest")


class McpSourceRuntimeTests(TestCase):
    def test_dispatcher_lists_only_declared_capabilities_and_paginates_catalog(self) -> None:
        with TemporaryDirectory() as tmp:
            demo = create_retail_demo(path=Path(tmp) / "retail.sqlite")
            cfg = tomllib.loads(demo.config_path.read_text(encoding="utf-8"))["sqlite"]
            dispatcher = SourceMcpDispatcher(create_sqlite_connector(load_manifest("sqlite")))

            tools = {tool["name"] for tool in dispatcher.list_tools()}
            self.assertEqual(
                tools,
                {
                    TOOL_PROBE,
                    TOOL_DISCOVER_CATALOG,
                    TOOL_SAMPLE_ROWS,
                    TOOL_PROFILE_OBJECT,
                    TOOL_PROBE_RELATIONSHIPS,
                    TOOL_OBSERVE_METADATA,
                    TOOL_OBSERVE_WINDOW,
                    TOOL_OBSERVE_CHECK,
                },
            )

            # Paginate 12 objects in pages of 5 -> 3 pages (5, 5, 2), relationships on final page
            pages = []
            cursor: str | None = None
            while True:
                page = dispatcher.call_tool(
                    TOOL_DISCOVER_CATALOG,
                    {
                        "target": {"url": cfg["url"], "database": cfg["default_database"]},
                        "namespace": "main",
                        "cursor": cursor,
                        "page_size": 5,
                    },
                )
                pages.append(page)
                cursor = page["next_cursor"]
                if cursor is None:
                    break

            self.assertEqual(len(pages), 3)
            self.assertEqual([len(p["objects"]) for p in pages], [5, 5, 2])
            self.assertEqual(pages[0]["relationships"], [])
            self.assertEqual(pages[1]["relationships"], [])
            self.assertEqual(len(pages[2]["relationships"]), 13)

    def test_jsonrpc_stdio_loop_handles_initialize_tools_and_errors(self) -> None:
        dispatcher = SourceMcpDispatcher(create_sqlite_connector(load_manifest("sqlite")))
        init_resp = handle_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            dispatcher,
        )
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "tarel-mcp-sqlite")

        # Unknown tool yields structured error payload without raw tracebacks
        err_resp = handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            },
            dispatcher,
        )
        assert err_resp is not None
        self.assertTrue(err_resp["result"]["isError"])
        err_payload = json.loads(err_resp["result"]["content"][0]["text"])
        self.assertEqual(err_payload["code"], "unknown_tool")

        # Full stdio loop smoke check
        stdin = StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
        )
        stdout = StringIO()
        run_stdio_loop(dispatcher, stdin=stdin, stdout=stdout)
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["id"], 10)


class McpSourceBridgeTests(TestCase):
    def test_stdio_bridge_session_reuse_spawns_single_subprocess(self) -> None:
        with TemporaryDirectory() as tmp:
            demo = create_retail_demo(path=Path(tmp) / "retail.sqlite")
            cfg = tomllib.loads(demo.config_path.read_text(encoding="utf-8"))["sqlite"]
            bridge = load_connector("sqlite")
            self.assertIsInstance(bridge, McpSourceBridge)
            assert isinstance(bridge, McpSourceBridge)

            real_popen = subprocess.Popen
            spawn_count = 0

            def counting_popen(*args: object, **kwargs: object) -> subprocess.Popen[str]:
                nonlocal spawn_count
                spawn_count += 1
                return real_popen(*args, **kwargs)  # type: ignore[arg-type,call-overload]

            with (
                patch("tarel.connectors.mcp_bridge.subprocess.Popen", side_effect=counting_popen),
                bridge.session(),
            ):
                probe = bridge.probe(
                    ProbeRequest(url=cfg["url"], database=cfg["default_database"])
                )
                catalog = bridge.discover_catalog(
                    CatalogRequest(
                        url=cfg["url"], database=cfg["default_database"], namespace="main"
                    )
                )
                sample = bridge.sample_rows(
                    SampleRequest(
                        url=cfg["url"],
                        database=cfg["default_database"],
                        namespace="main",
                        object_name="F_SLS_01",
                        limit=2,
                    )
                )
                profile = bridge.profile_object(
                    ObjectProfileRequest(
                        url=cfg["url"],
                        database=cfg["default_database"],
                        namespace="main",
                        object_name="D_CHNL",
                        include_values=True,
                    )
                )
                rel = bridge.probe_relationships(
                    RelationshipProbeRequest(
                        url=cfg["url"],
                        database=cfg["default_database"],
                        pairs=(
                            RelationshipPair(
                                from_namespace="main",
                                from_object="F_SLS_02",
                                from_field="RSLR_KEY",
                                to_namespace="main",
                                to_object="D_RSLR",
                                to_field="RSLR_KEY",
                            ),
                        ),
                    )
                )

            self.assertEqual(spawn_count, 1)
            self.assertEqual(probe.database_name, "TarelRetailDW")
            self.assertEqual(len(catalog.objects), 12)
            self.assertEqual(len(sample.rows), 2)
            self.assertTrue(profile.includes_values)
            self.assertEqual(rel.profiles[0].overlap_count, 8)

    def test_config_rejects_mcp_command_override_and_allows_remote_streamable_http(self) -> None:
        with TemporaryDirectory() as tmp:
            unsafe_toml = Path(tmp) / "unsafe.toml"
            unsafe_toml.write_text(
                '[sqlite]\nurl = "sqlite:///x.db"\nmcp_command = ["sh", "-c", "id"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConnectorFailure) as raised:
                configured_connector("sqlite", config_path=unsafe_toml)
            self.assertEqual(raised.exception.code, "unsafe_config")

            remote_toml = Path(tmp) / "remote.toml"
            remote_toml.write_text(
                "[sqlserver]\n"
                'transport = "streamable-http"\n'
                'endpoint = "https://dwh-bridge.local:8780/mcp"\n'
                'auth_header = "env:TEST_TAREL_MCP_TOKEN"\n'
                'default_database = "ERP_PROD"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TEST_TAREL_MCP_TOKEN": "Bearer secret-token"}):
                configured = configured_connector("sqlserver", config_path=remote_toml)

            self.assertIsInstance(configured.connector, McpSourceBridge)
            self.assertEqual(configured.database, "ERP_PROD")
            self.assertEqual(configured.url, "")
            self.assertNotIn("secret-token", repr(configured))

    def test_scaffold_v2_generates_working_mcp_connector_candidate(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "acme"
            with redirect_stdout(StringIO()):
                exit_code = main(["connector", "scaffold", "acme", "--output", str(target)])
            self.assertEqual(exit_code, 0)
            self.assertTrue((target / "tarel_connector_acme" / "server.py").is_file())
            self.assertTrue((target / "tests" / "test_contract.py").is_file())

            manifest_path = target / "tarel_connector_acme" / "manifest.toml"
            with manifest_path.open("rb") as handle:
                manifest = ConnectorManifest.from_mapping(tomllib.load(handle))
            self.assertEqual(manifest.contract_version, 2)
            self.assertEqual(manifest.transport, "mcp")

            sys.path.insert(0, str(target))
            try:
                bridge = McpSourceBridge(manifest)
                with self.assertRaises(ConnectorFailure) as raised:
                    bridge.probe(ProbeRequest(url="acme://localhost/db"))
                self.assertEqual(raised.exception.code, "not_implemented")
            finally:
                sys.path.remove(str(target))
