"""MCP server entrypoint (`tarel.source-mcp.v1`) for the built-in SQL Server connector."""

from __future__ import annotations

from collections.abc import Sequence

from tarel.connectors.host import load_manifest
from tarel.connectors.mcp_runtime import serve_connector_cli
from tarel.connectors.sqlserver.connector import create_connector


def main(argv: Sequence[str] | None = None) -> None:
    connector = create_connector(load_manifest("sqlserver"))
    serve_connector_cli(connector, argv)


if __name__ == "__main__":
    main()
