# TAREL

**One graph. From a single database to your entire data estate.**

[![PyPI](https://img.shields.io/pypi/v/tarel)](https://pypi.org/project/tarel/)
[![Python](https://img.shields.io/pypi/pyversions/tarel)](https://pypi.org/project/tarel/)
[![CI](https://github.com/mpsgitai/tarel/actions/workflows/ci.yml/badge.svg)](https://github.com/mpsgitai/tarel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

TAREL is an open-source, local-first analytics context compiler
and knowledge graph for data engineers, data governance teams
and AI coding agents.

Discover databases, trace SQL lineage, understand business
semantics and navigate dependencies across complex information
systems.

[Documentation](docs/README.md) ·
[Getting Started](docs/retail-demo.md) ·
[For AI Agents](#built-for-coding-agents)

## Try it locally

```bash
pip install tarel
tarel demo create retail-dwh
tarel source configure retail-local --connector sqlite \
  --config-ref state:demos/retail-dwh.toml --namespace main
tarel source build retail-local retail-demo
tarel graph objects retail-demo --limit 10
```

Build a graph from a synthetic retail data warehouse and list
its objects. The [Retail DWH walkthrough](docs/retail-demo.md)
continues with relationships, semantic annotations, search,
context packets and schema drift.

No credentials. No cloud services. No LLM required.

## The TAREL Graph

**A compact, composable file format for knowledge about
data systems.**

Each source can have its own independent graph. Combine
these subgraphs into larger workspaces, from a single
database to a distributed enterprise data landscape.

```text
TAREL Workspace
│
├── ERP Graph
├── CRM Graph
├── Data Warehouse Graph
└── Business Intelligence Graph
```

Together, they provide a reusable, navigable map of
your information systems.

| Knowledge | Question |
|---|---|
| Structure | What exists? |
| Semantics | What does it mean? |
| Relationships | How is it connected? |
| Lineage | Where does it come from? |
| Evolution | What has changed? |
| Anomalies | What looks unusual? |
| Evidence | How do we know? |

Store locally. Combine graphs. Refresh incrementally.
Retrieve only what you need.

No dedicated graph database or central server required.

## Keep your graph up to date

Run TAREL on demand or schedule it overnight alongside
your existing ETL pipelines.

- Discover new tables and columns.
- Detect schema changes.
- Refresh metadata incrementally.
- Annotate newly discovered objects.
- Monitor statistical deviations with `tarel observe`.

Preserve existing knowledge and review what changed
since the last run.

**Your data systems evolve. Your graph evolves with them.**

## Explore your data landscape

![TAREL Space and Lineage](docs/assets/space-to-lineage.gif)

### Data Engineering

- Explore undocumented databases and data warehouses.
- Trace SQL and table-level lineage.
- Understand ETL pipelines and stored procedure dependencies.
- Discover relationships across source systems.
- Perform impact analysis before changing a schema.
- Investigate unexpected changes in data quality.

### Data Governance

- Build a lightweight, searchable data catalog.
- Connect business terminology to physical data.
- Review semantic annotations and supporting evidence.
- Document competing metric definitions across systems.
- Trace business measures back to their original sources.
- Integrate knowledge from existing semantic layers.

### AI Agents

- Give coding agents persistent database context.
- Search metadata by technical name or business meaning.
- Retrieve relevant subgraphs within explicit token budgets.
- Identify what changed since the last refresh.
- Generate and review semantic annotations.
- Extend discovery through custom connectors.

## Follow a metric back to its source

*Where does the revenue figure in this report come from?*

![End-to-end semantic lineage](https://raw.githubusercontent.com/mpsgitai/tarel/master/docs/assets/report-lineage.png)

Follow a measure through semantic models, SQL transformations,
ETL processes and stored procedures to its physical source
tables.

Inspect the evidence behind each connection and identify
gaps in existing knowledge.

Workflow dependencies and actual data flow remain distinct.

## Let agents build knowledge you can review

TAREL helps agents progressively enrich technical metadata
with descriptions, synonyms, business definitions and
relationship proposals.

![Semantic annotations](https://raw.githubusercontent.com/mpsgitai/tarel/master/docs/assets/tarel-field-annotation-inspector.png)

Annotations can be generated automatically, reviewed by
humans and reused across projects, sessions and models.

Start with an undocumented database. Build institutional
knowledge over time.

## Investigate what changed overnight

*Why did net revenue decline in Germany yesterday?*

`tarel observe` adds aggregate-only historical observations
to your existing graphs: coverage, freshness, distribution
drift and measure conservation, without storing raw rows.

Combine these signals with metadata, relationships
and lineage to investigate unexpected changes and identify
potentially affected downstream reports.

Observed deviations provide starting points for investigation.
Root causes require supporting evidence.

## Built for coding agents

Use TAREL with Claude Code, Codex, Cursor or your own
agent harness through the CLI and Python SDK.

```bash
tarel search retail-demo "revenue"
```

```bash
tarel graph objects retail-demo --limit 10
```

Built-in lexical search, optional local embeddings and
graph traversal help agents retrieve focused context
from large information systems.

![Agent context retrieval](https://raw.githubusercontent.com/mpsgitai/tarel/master/docs/assets/gui-context-preview.png)

Ask questions like:

- Which tables contain customer information?
- How is net revenue defined across different systems?
- Which reports depend on this stored procedure?
- What changed overnight?
- Which upstream dependencies could explain this anomaly?

Agents can progressively discover, annotate and reuse
knowledge across sessions, projects and models.

TAREL provides the context. Your agent performs the analysis.

## From local to multi-cloud

Start with a single SQLite database or SQL Server warehouse.

Extend discovery to additional databases, cloud platforms,
semantic layers and orchestration systems through connectors
and importers.

Independent installations can publish approved metadata
to a central workspace, enabling distributed knowledge
management across on-premises, hybrid and multi-cloud
environments.

Source graphs remain independently maintainable.

Metadata synchronization is experimental and transfers
approved metadata without copying underlying business data.

## Extend TAREL

Every information system has its own conventions,
legacy applications and internal frameworks.

Agents and developers can implement additional connectors
and importers against TAREL's existing contracts.

Review, test and activate extensions as needed.

The graph grows with your information infrastructure.

## Design philosophy

**TAREL stores knowledge about an information system.
It does not reimplement that system.**

Existing SQL transformations, business rules, calculations
and semantic models remain authoritative.

TAREL describes and connects them into a reusable
representation that humans and agents can navigate.

- Local-first
- File-based and composable
- Incrementally maintainable
- Evidence-backed
- Model-independent
- Extensible through open contracts
- No mandatory third-party runtime dependencies in the core

## Ecosystem

| Project | Purpose |
|---|---|
| [TAREL](https://github.com/mpsgitai/tarel) | Graph, metadata discovery, semantics, lineage and retrieval |
| [TAREL Hub](https://github.com/mpsgitai/tarel-hub) | Connectors, importers and extensions |

Individual components have different maturity levels
and can be adopted independently where supported.

## Documentation

- [Getting started](docs/retail-demo.md)
- [CLI reference](docs/cli-reference.md)
- [Python SDK](docs/cli-reference.md#python-sdk)
- [Architecture](docs/architecture.md)
- [Graph contracts](docs/contracts.md)
- [SQL lineage](docs/static-lineage.md)
- [dbt integration](docs/dbt-lineage.md)
- [Metadata synchronization](docs/sync.md)
- [Offline installation](docs/offline-bundles.md)
- [Enterprise workshop](docs/workshop.md)
- [Upgrade notes](docs/upgrading.md)
- [All documentation](docs/README.md)

## Contributing

Contributions, connector implementations, bug reports
and real-world use cases are welcome.

See [CONTRIBUTING.md](CONTRIBUTING.md) to get started.

## License

TAREL is free and open source under the MIT License.

**Pre-alpha** · [Security](SECURITY.md) · [License](LICENSE)
