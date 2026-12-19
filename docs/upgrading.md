# Upgrade notes

## From 0.0.3 to 0.0.4

JSON output is unchanged, but some flags and defaults are not.

- `search`, `context build`, `context prefix` and `grounding` take the workspace by name:
  `tarel search enterprise "revenue" --workspace` becomes
  `tarel search "revenue" --workspace enterprise`.
- `graph header`, `graph objects`, `graph slice` and `graph rebuild-index` print text by default;
  pass `--format json` for the previous output.
- `semantic import`, `list`, `show` and `edit` select their output with `--format` instead of
  `--output`; the input format of `semantic import` moved from `--format` to `--source-format`.

Existing retrieval indexes keep working; see their
[embedding input state](contracts.md#embedding-input).

[Documentation index](README.md)
