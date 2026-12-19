# TAREL documentation

Start with the [Retail DWH demo](retail-demo.md) for a local, credential-free walkthrough.

| Guide | Use it to |
| --- | --- |
| [CLI reference](cli-reference.md) | Look up every command, argument, default, result, and related contract |
| [Architecture and extensions](architecture.md) | Understand the graph, adapter boundaries, and reviewed self-modification |
| [Portable `.tarel` packages](package-format.md) | Share verified metadata snapshots without indexes, credentials, or source data |
| [Offline bundles](offline-bundles.md) | Install TAREL and hub packages on a computer without internet access |
| [Metadata sync](sync.md) | Publish approved metadata from several installations to a central view (experimental) |
| [Static lineage analysis](static-lineage.md) | Use coding-agent, provider, or optional local SQLGlot analysis |
| [Declared dbt lineage](dbt-lineage.md) | Import manifest dependencies through the shared CLI/SDK build and refresh path |
| [Demo warehouse](retail-demo.md) | Build and inspect a reproducible source |
| [Three-day workshop](workshop.md) | Apply TAREL to an enterprise landscape with a harness |
| [Experimental architecture browser](architecture-ui.md) | Explore layers and collections; edit a separate local architecture map |
| [Upgrade notes](upgrading.md) | Adjust scripts to flags and defaults that changed between releases |

The [contract reference](contracts.md) documents formats and shared rules. The
[Python SDK](cli-reference.md#python-sdk) uses the same application paths as the CLI.

The CLI reference is generated from the parser and curated notes. Run
`python tools/generate_cli_reference.py` after changing commands or SDK signatures;
CI checks that the generated page stays current. CLI syntax examples are templates unless a
demo explicitly supplies their resources. Provider calls and database queries require the
corresponding configuration.

[Project README](../README.md)
