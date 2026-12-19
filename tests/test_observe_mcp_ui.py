"""Tests for Slice 4: MCP `tarel_observe` parity and UI Coverage Ledger / Pulse integration."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from pathlib import Path

from tarel.anomaly_history import pulse_overview
from tarel.anomaly_signals import load_anomaly_signals_for_graphs
from tarel.cli import main as cli_main
from tarel.mcp import McpServerConfig, TarelMcpDispatcher
from tarel.sdk import Tarel
from tarel.ui.backend import TarelUIBackend
from tarel.ui.contracts import UIConfig


def _setup_demo_state(root: Path) -> Path:
    state_root = root / ".tarel"
    db_path = root / "retail.sqlite"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE fact_orders (
                order_id INTEGER PRIMARY KEY,
                invoice_date_key INTEGER NOT NULL,
                net_amount REAL NOT NULL
            );
            CREATE VIEW v_orders AS SELECT * FROM fact_orders;
            """
        )
        start = date(2026, 12, 1)
        oid = 1
        for offset in range(10):
            d = start + timedelta(days=offset)
            dk = d.year * 10_000 + d.month * 100 + d.day
            for _ in range(15):
                conn.execute("INSERT INTO fact_orders VALUES (?, ?, ?)", (oid, dk, 42.5))
                oid += 1
        conn.commit()

    client = Tarel(state_root)
    cfg = state_root / "configs" / "r.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[sqlite]\nurl = "sqlite:///{db_path.resolve().as_posix()}"\n', encoding="utf-8"
    )
    client.source.configure(
        "r_src",
        connector="sqlite",
        config_reference="state:configs/r.toml",
        namespace="main",
        enrichment_permissions=("aggregates", "small_domains"),
    )
    client.source.build_graph("r_src", "retail")
    doc = client.graph.load("retail")
    fact_id = next(n.id for n in doc.nodes if n.label == "main.fact_orders")
    client.observe.set_policy("retail", fact_id, level="standard")
    client.observe.run(graphs=("retail",), as_of="2026-12-10", lookback_days=10)
    return state_root


class ObserveMcpAndUiTests(unittest.TestCase):
    def test_mcp_observe_matches_cli_json_payloads_and_stays_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = _setup_demo_state(Path(tmp))
            dispatcher = TarelMcpDispatcher(McpServerConfig(state_root=state_root))
            self.assertIn("tarel_observe", dispatcher.available_tools())

            # Default MCP `tarel_observe(action='digest')` is compact and matches CLI --compact
            mcp_digest_compact = dispatcher.observe(
                action="digest", graph="retail", as_of="2026-12-10"
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "observe",
                        "digest",
                        "--state-root",
                        str(state_root),
                        "--graph",
                        "retail",
                        "--as-of",
                        "2026-12-10",
                        "--compact",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            cli_digest_compact = json.loads(buf.getvalue())
            self.assertEqual(mcp_digest_compact, cli_digest_compact)
            self.assertTrue(mcp_digest_compact["compact"])
            self.assertEqual(mcp_digest_compact["pulse"]["objects"], [])

            # Full MCP `tarel_observe(action='digest', compact=False)` matches full CLI JSON
            mcp_digest_full = dispatcher.observe(
                action="digest", graph="retail", as_of="2026-12-10", compact=False
            )
            buf_full = io.StringIO()
            with redirect_stdout(buf_full):
                rc_full = cli_main(
                    [
                        "observe",
                        "digest",
                        "--state-root",
                        str(state_root),
                        "--graph",
                        "retail",
                        "--as-of",
                        "2026-12-10",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc_full, 0)
            self.assertEqual(mcp_digest_full, json.loads(buf_full.getvalue()))

            # Compare MCP `tarel_observe(action='coverage')` (compact default) vs CLI coverage JSON
            mcp_cov = dispatcher.observe(action="coverage", graph="retail")
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "observe",
                        "coverage",
                        "--state-root",
                        str(state_root),
                        "--graph",
                        "retail",
                        "--compact",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc2, 0)
            cli_cov = json.loads(buf2.getvalue())
            self.assertEqual(mcp_cov, cli_cov)
            self.assertEqual(mcp_cov["coverage"]["observed"], 1)
            self.assertEqual(mcp_cov["coverage"]["degraded"], 1)

    def test_ui_bootstrap_and_pulse_surface_coverage_ledger_and_depth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = _setup_demo_state(Path(tmp))
            client = Tarel(state_root)

            # Opt-in invariant: without anomaly=True, bootstrap['anomaly'] is absent/None
            plain_backend = TarelUIBackend(UIConfig(graph="retail"), runtime=client.runtime)
            plain_boot = plain_backend.bootstrap()
            self.assertIsNone(plain_boot.get("anomaly"))

            # With anomaly=True: bootstrap carries Coverage Ledger + depth badges
            obs_backend = TarelUIBackend(
                UIConfig(graph="retail", anomaly=True), runtime=client.runtime
            )
            obs_boot = obs_backend.bootstrap()
            anomaly_meta = obs_boot["anomaly"]
            assert isinstance(anomaly_meta, dict)
            self.assertTrue(anomaly_meta["enabled"])
            self.assertEqual(anomaly_meta["coverage"]["observed"], 1)
            self.assertEqual(anomaly_meta["coverage"]["degraded"], 1)

            doc = client.graph.load("retail")
            signals = load_anomaly_signals_for_graphs(
                (doc,), anomaly_dir=state_root / "anomaly"
            )
            scope_objs = {
                ("retail", n.id): {"id": n.id, "label": n.label, "type": n.type}
                for n in doc.nodes
                if n.type in {"table", "view"}
            }
            pulse = pulse_overview(state_root / "anomaly", scope_objs, signals, days=30)
            self.assertEqual(pulse["coverage"]["observed"], 1)  # type: ignore[index]
            by_label = {item["label"]: item for item in pulse["objects"]}  # type: ignore[union-attr]
            self.assertEqual(by_label["main.fact_orders"]["depth"], "L2")
            self.assertEqual(
                by_label["main.v_orders"]["coverage_reason"], "virtual_view_uncounted"
            )


if __name__ == "__main__":
    unittest.main()
