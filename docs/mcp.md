# TAREL MCP Server (`tarel mcp serve`)

`tarel mcp serve` exposes the **TAREL SDK (`Tarel(state_root)`)** as a standardized, coarse-grained Model Context Protocol (MCP) server for coding and BI agents.

## Architectural Boundary: `tarel-meta` vs. `execution-mcp`

TAREL is strictly the **metadata, semantic, retrieval, grounding, and lineage authority** — never a business-data query engine.

- **`tarel-meta` (`tarel mcp serve`)**: Serves catalog overviews, paginated graph inspection, lexical/BM25/hybrid search, budgeted semantic context, exact table/column grounding, lineage tracing, and curated focus scopes.
- **`execution-mcp` (separate server)**: Runs authorized SQL, DuckDB, Python, or DAX queries against source systems or analytical frames (for example, `tarel-bi` in TAREL Harness).

Keeping these two MCP servers separate ensures agents ground themselves in reviewed metadata first, while business-data execution remains independently governed and auditable.

### Policy Seam for Tarel Wall

Every MCP tool invocation passes through `tarel.mcp.policy.PolicyHook` with an immutable `ToolCallContext(tool_name, profile, workspace, state_root, args)`:

- `before_tool_call(context) -> PolicyDecision | None`: Allow, deny (with structured error code/hint), or rewrite arguments.
- `after_tool_call(context, result) -> dict[str, Any]`: Audit or redact responses before serialization.

By default `NoOpPolicyHook` is attached. **Tarel Wall** can later enforce workspace allowlists, PII redaction, and audit logging directly at this boundary without modifying tool handlers.

---

## Installation & CLI Usage

Install the optional MCP extra:

```bash
pip install "tarel[mcp]"
```

Start the server with an **explicit** state root (no implicit CWD `.tarel` fallback):

```bash
# Default read-only metadata profile over stdio
tarel mcp serve --state-root /path/to/.tarel --workspace analytics

# Streamable HTTP on loopback
tarel mcp serve --state-root /path/to/.tarel \
  --transport streamable-http --host 127.0.0.1 --port 8770

# Opt-in draft-annotation profile (never overwrites validated/reviewed annotations)
tarel mcp serve --state-root /path/to/.tarel --profile meta-write
```

You may also supply the state root via `TAREL_STATE_ROOT=/path/to/.tarel`.

---

## Coarse-Grained Tool Surface

| Tool | Profile | Purpose |
| --- | --- | --- |
| `tarel_catalog_overview` | `meta`, `meta-write` | Compact counts & summaries of workspaces, graphs, focuses, and lineages. |
| `tarel_graph_inspect` | `meta`, `meta-write` | `mode="header"`, paginated `mode="objects"` (`offset`, `limit`, `namespace`), or `mode="slice"` (`object_ids`: labels or ids). |
| `tarel_search` | `meta`, `meta-write` | Unified search (`lexical` \| `bm25` \| `hybrid`) over a graph or workspace; workspace searches take `exclude_graphs`, `diversity`, `max_per_graph`, `collapse_duplicates`. |
| `tarel_context` | `meta`, `meta-write` | Budgeted semantic context packet (`max_objects`, `max_characters`). |
| `tarel_context_bootstrap` | `meta`, `meta-write` | Adaptive context bootstrap (`full`, `lineage_focus`, `workspace_scope`, or `retrieval`) under `budget_tokens`, with explicit completeness and `next_actions`. |
| `tarel_grounding` | `meta`, `meta-write` | Exact schema/key/annotation grounding for concrete `object_ids`, or a question grounding bundle. |
| `tarel_lineage_trace` | `meta`, `meta-write` | One `reference` with `direction` `up` \| `down` \| `both`, a batch of `references`, or `mode="tables"`. Sources (`lineages`, `graphs`, `sources`, `workspace`) resolve automatically when omitted. |
| `tarel_focus` | `meta`, `meta-write` | `action="list"` or `action="show"` for curated focus scopes. |
| `tarel_metrics` | `meta`, `meta-write` | Scoped metrics of a `workspace`: `action="list"`, `"show"` (`term`), `"check"` or `"candidates"`; `system` and `zone` narrow the scope. Read-only. |
| `tarel_observe` | `meta`, `meta-write` | Aggregate-only observation state: `action="digest"` (findings, coverage ledger, cost) or `action="coverage"` (per-graph/object observed, degraded, and blind breakdown). Defaults to `compact=True` (bounded, token-safe; pass `max_entries`, `status_filter`, or `compact=False`). Read-only; never queries live sources. |
| `tarel_semantic_inspect` | `meta`, `meta-write` | Imported semantic-layer models: `action="formats"`, `"list"` (`graph`) or `"show"` (`name`; source content omitted; an import larger than `max_characters`, default 16,000, clamped to 64,000, returns its summary with `truncated: true`). Read-only. |
| `tarel_semantic_impact` | `meta`, `meta-write` | Which imported fields and metrics a change may touch: `graph` with `fields`, `objects` and/or `from_observe` (`as_of`), widened through lineage unless `include_lineage=False`; buckets `affected`, `unknown`, `not_affected`. Never recomputes a metric. |
| `tarel_annotate_draft` | `meta-write` only | Applies draft proposals with provenance; rejects overwriting `validated` or human-reviewed annotations. |

The semantic write verbs (`import`, `bind`, `edit`, `review`, `propose`, `apply`, `run`) are deliberately CLI/SDK-only: they change TAREL state or source files and need a human approval step that an agent tool call cannot provide.

Every tool enforces hard caps and returns explicit `truncated` fields. Failures return structured JSON (`status: "error"`, `code`, `message`, `hint`, `retryable`, and `details` such as `candidates` or a corrected `suggestion`) without raw tracebacks.

### Same payload as the CLI

Lineage traces and batches, `tarel_focus(action="show")`, `tarel_graph_inspect(mode="slice")`, `tarel_metrics`, `tarel_observe`, `tarel_semantic_inspect`, `tarel_semantic_impact` and `tarel_search` return `{"status": "ok", ...}` plus exactly the compact JSON that the matching CLI command prints with `--format json` (`lineage trace|batch`, `focus show --view compact`, `graph slice --view compact`, `metric list|show|check|candidates`, `observe digest|coverage`, `semantic formats|list|show|impact`, `search --view compact`); slice and batch results add `mode`, metric and observe results add `action`. Workspace searches and contexts carry `scoped_metrics` anchors only when the workspace defines metrics. Both come from the same use cases, so the shapes in [contracts](contracts.md#compact-projections-and-errors) apply unchanged. One deliberate difference: `tarel_semantic_inspect(action="show")` returns only the import summary with `truncated: true` when the full import exceeds `max_characters`; the CLI always prints the whole import.

Every tool result is JSON on one line without indentation, as the CLI prints compact JSON.

Compact reads always carry a token budget: `budget_tokens` defaults to 4,000 and is clamped to 16,000 (`budget_clamped_to` then reports it). When `truncated_reason` is `"budget"`, pass `next.cursor` back as `cursor` for the rest; see [Token budgets and cursors](contracts.md#token-budgets-and-cursors). `view="full"` returns the complete record instead and takes no budget or cursor.

---

## Client Configuration Examples

### DeepSeek Harness (`cordis.tarel.patch.yml`)

```yaml
plugins:
  "@deepseek-ai/dsh-mcp-client":
    servers:
      tarel-meta:
        transport: stdio
        command: /path/to/.venv/bin/tarel
        args:
          - mcp
          - serve
          - --state-root
          - /path/to/.tarel
          - --workspace
          - analytics
```

### Claude Desktop / Claude Code (`mcpServers`)

```json
{
  "mcpServers": {
    "tarel-meta": {
      "command": "tarel",
      "args": [
        "mcp",
        "serve",
        "--state-root",
        "/path/to/.tarel",
        "--profile",
        "meta"
      ]
    }
  }
}
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.tarel-meta]
command = "tarel"
args = ["mcp", "serve", "--state-root", "/path/to/.tarel", "--workspace", "analytics"]
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "tarel-meta": {
      "command": "tarel",
      "args": ["mcp", "serve", "--state-root", "/path/to/.tarel"]
    }
  }
}
```
