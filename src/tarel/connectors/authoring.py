"""Create isolated, inactive connector candidates for humans and coding agents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tarel.connectors.contracts import ConnectorFailure

_CONNECTOR_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


@dataclass(frozen=True, slots=True)
class ScaffoldResult:
    name: str
    path: Path


def scaffold_connector(name: str, *, output: Path | None = None) -> ScaffoldResult:
    if not _CONNECTOR_NAME.fullmatch(name):
        raise ConnectorFailure(
            "invalid_connector_name",
            "Connector names must start with a lowercase letter and contain only "
            "lowercase letters, numbers, underscores, or hyphens.",
        )

    target = (output or Path(name)).expanduser().resolve()
    if target.exists():
        raise ConnectorFailure("target_exists", f"Scaffold target already exists: {target}")

    module_name = f"tarel_connector_{name.replace('-', '_')}"
    files = _scaffold_files(name=name, module_name=module_name)
    try:
        for relative_path, content in files.items():
            path = target / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise ConnectorFailure("scaffold_failed", f"Could not create scaffold: {target}") from exc
    return ScaffoldResult(name=name, path=target)


def _scaffold_files(*, name: str, module_name: str) -> dict[Path, str]:
    return {
        Path("CONNECTOR_TASK.md"): _task_template(name),
        Path("README.md"): _readme_template(name),
        Path("pyproject.toml"): _pyproject_template(name, module_name),
        Path(module_name) / "__init__.py": "",
        Path(module_name) / "connector.py": _connector_template(name),
        Path(module_name) / "server.py": _server_template(name, module_name),
        Path(module_name) / "manifest.toml": _manifest_template(name, module_name),
        Path(module_name) / "references" / "authoring.md": _authoring_reference_template(name),
        Path(module_name) / "references" / "dialect.md": _dialect_reference_template(name),
        Path("tests") / "test_contract.py": _contract_test_template(name, module_name),
    }


def _pyproject_template(name: str, module_name: str) -> str:
    return f'''[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "tarel-connector-{name}"
version = "0.0.1"
description = "Private {name} MCP source connector adapter for TAREL."
requires-python = ">=3.11"
dependencies = ["tarel>=0.0.6,<1"]

[project.scripts]
tarel-mcp-{name} = "{module_name}.server:main"

[project.entry-points."tarel.connectors"]
{name} = "{module_name}.connector:create_connector"

[tool.hatch.build.targets.wheel]
packages = ["{module_name}"]

[tool.hatch.build]
include = ["{module_name}/manifest.toml", "{module_name}/references/*.md"]
'''


def _manifest_template(name: str, module_name: str) -> str:
    return f'''[connector]
contract_version = 2
name = "{name}"
version = "0.0.1"
source_type = "{name}"
transport = "mcp"
mcp_protocol = "tarel.source-mcp.v1"
mcp_command = ["__python__", "-m", "{module_name}.server"]
mcp_transports = ["stdio", "streamable-http"]
entrypoint = "{module_name}.connector:create_connector"
extra = "{name}"
capabilities = ["probe", "discover_catalog"]
dependencies = []
permissions = ["read"]
dialect = "replace_me"
references = ["references/authoring.md", "references/dialect.md"]
'''


def _server_template(name: str, module_name: str) -> str:
    return f'''"""MCP server entrypoint (`tarel.source-mcp.v1`) for the {name} connector."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from pathlib import Path

from tarel.connectors.contracts import ConnectorManifest
from tarel.connectors.mcp_runtime import serve_connector_cli

from {module_name}.connector import create_connector

_MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.toml"


def _load_local_manifest() -> ConnectorManifest:
    with _MANIFEST_PATH.open("rb") as handle:
        return ConnectorManifest.from_mapping(tomllib.load(handle))


def main(argv: Sequence[str] | None = None) -> None:
    connector = create_connector(_load_local_manifest())
    serve_connector_cli(connector, argv)


if __name__ == "__main__":
    main()
'''


def _contract_test_template(name: str, module_name: str) -> str:
    return f'''"""Contract smoke test for the {name} MCP source connector."""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest import TestCase

from tarel.connectors.contracts import ConnectorFailure, ConnectorManifest, ProbeRequest
from tarel.connectors.mcp_bridge import McpSourceBridge


class {name.replace("-", "_").title().replace("_", "")}ContractTest(TestCase):
    def test_manifest_and_mcp_stdio_roundtrip(self) -> None:
        manifest_path = Path(__file__).resolve().parent.parent / "{module_name}" / "manifest.toml"
        with manifest_path.open("rb") as handle:
            manifest = ConnectorManifest.from_mapping(tomllib.load(handle))

        self.assertEqual(manifest.contract_version, 2)
        self.assertEqual(manifest.transport, "mcp")
        bridge = McpSourceBridge(manifest)
        with self.assertRaises(ConnectorFailure) as raised:
            bridge.probe(ProbeRequest(url="replace://example"))
        self.assertEqual(raised.exception.code, "not_implemented")
'''


def _connector_template(name: str) -> str:
    class_name = "".join(part.capitalize() for part in re.split(r"[-_]", name)) + "Connector"
    return f'''"""Candidate {name} connector. This module is inactive until human approval."""

from tarel.connectors.contracts import (
    CatalogRequest,
    CatalogResult,
    ConnectorFailure,
    ConnectorManifest,
    ProbeRequest,
    ProbeResult,
)


class {class_name}:
    def __init__(self, manifest: ConnectorManifest) -> None:
        self.manifest = manifest

    def probe(self, request: ProbeRequest) -> ProbeResult:
        raise ConnectorFailure("not_implemented", "Implement a bounded read-only probe.")

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        raise ConnectorFailure(
            "not_implemented",
            "Implement read-only namespace, object, and field discovery.",
        )


def create_connector(manifest: ConnectorManifest) -> {class_name}:
    return {class_name}(manifest)
'''


def _task_template(name: str) -> str:
    return f"""# TAREL Connector Task: {name}

Create an MCP source connector that implements contract version 2 (`tarel.source-mcp.v1`)
with exactly these first capabilities:

1. `probe`: establish a bounded connection and return source identity.
2. `discover_catalog`: return namespaces, tables or equivalent objects, and fields in stable order.

`server.py` already exposes your connector over MCP stdio and optional streamable-http via
`tarel.connectors.mcp_runtime.serve_connector_cli`; implement your read-only source logic in
`connector.py`.

## Boundaries

- Use read-only operations and parameterized queries.
- Keep drivers optional and import them only inside the connector adapter.
- Never copy credentials into code, manifests, prompts, references, fixtures, or output.
- Return `ConnectorFailure` for expected failures and never silently omit failed observations.
- Do not edit TAREL kernel contracts to accommodate this candidate.
- Do not activate or install generated code without human review.

## Research

Use official vendor documentation when connection behavior, metadata APIs, or SQL dialect details
are unknown. Record concise findings and source links under `references/`. For proprietary systems,
store only permitted notes, links, tested queries, and version constraints—not copied manuals.

## Completion

- Replace the manifest placeholders and declare the real optional dependencies.
- Implement and locally test `probe` before implementing `discover_catalog`.
- Document the dialect and every metadata query category.
- Run both capabilities against a private test source without exposing its configuration.
- Stop for human code and result review; activation is a separate decision.
- After approval, install the adapter package so its `tarel.connectors` entry point becomes active.
"""


def _readme_template(name: str) -> str:
    return f"""# {name} connector candidate

This directory was generated by `tarel connector scaffold {name}`. It is an isolated candidate,
not an installed or trusted connector. Start with `CONNECTOR_TASK.md`. After implementation,
private-source testing, and human review, install this directory as a normal Python package.
"""


def _authoring_reference_template(name: str) -> str:
    return f"""# {name} authoring evidence

## Official sources

- Add source links here.

## Connection behavior

- Document tested, non-secret connection assumptions here.

## Metadata discovery

- Document metadata APIs or query categories here.

## Optional observation capabilities (`tarel.source-mcp.v1`)

To participate in integrated `tarel observe` (Coverage, Liveness, Shape, Conservation),
declare optional capabilities in `manifest.toml` and implement the matching methods:

- `observe_metadata` (Stage 1, zero table scan / zero file download): return native
  catalog/DMV/manifest/eTag counts and `version_token` (`pg_stat_user_tables`,
  `system.parts`, Iceberg snapshot manifests, `_delta_log`, Graph API `eTag`).
  Never auto-`COUNT(*)` virtual SQL views; return `row_count=None, note="virtual_view"`.
- `observe_window` (Stage 2, change-gated bounded sketch): compile sargable native range
  predicates (`native_date`, `yyyymmdd_int`, `iso8601_text`, `epoch_s`/`epoch_ms`; month
  grains `yyyy_mm_text`/`yyyymm_int` bucket on the month start with one point per month),
  respect `min_cohort_size` and `max_file_bytes`, and label approximations honestly
  (`origin="approx_window_query", is_estimate=True`).
- `observe_check` (Stage 3, L3 integrity): implement typed `measure_sum` and/or
  `key_orphan_rate` aggregate checks without ever returning raw keys or rows.


## Version constraints

- Document verified product or driver constraints here.
"""


def _dialect_reference_template(name: str) -> str:
    return f"""# {name} dialect notes

Document only the syntax and metadata behavior needed by this connector.

## Identifier quoting

## Parameter binding

## Catalog and namespace semantics

## Read-only metadata queries
"""
