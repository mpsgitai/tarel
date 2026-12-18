"""MCP server entrypoint (`tarel.source-mcp.v1`) for the built-in files connector."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from pathlib import Path

from tarel.connectors.contracts import ConnectorManifest
from tarel.connectors.files.connector import create_connector
from tarel.connectors.mcp_runtime import serve_connector_cli

_MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.toml"


def _load_local_manifest() -> ConnectorManifest:
    with _MANIFEST_PATH.open("rb") as handle:
        return ConnectorManifest.from_mapping(tomllib.load(handle))


def main(argv: Sequence[str] | None = None) -> None:
    connector = create_connector(_load_local_manifest())
    serve_connector_cli(connector, argv)


if __name__ == "__main__":
    main()
