"""SQLite time memory (`sketches.sqlite`) and atomic `.signals.json` sidecar store."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from tarel.atomic import write_atomic
from tarel.observe.contracts import (
    OBSERVE_SIGNALS_CONTRACT_VERSION,
    CoverageEntry,
    CoverageLedger,
    Finding,
    IgnoredWindow,
    ObserveError,
    PulseEntry,
    RunCostSummary,
    StoredObservation,
)

SKETCH_DB_NAME = "sketches.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id                    TEXT PRIMARY KEY,
    observed_at               TEXT NOT NULL,
    graph_name                TEXT NOT NULL,
    graph_revision            TEXT NOT NULL,
    physical_revision         TEXT NOT NULL,
    duration_ms               REAL NOT NULL DEFAULT 0.0,
    stage1_objects            INTEGER NOT NULL DEFAULT 0,
    stage2_objects            INTEGER NOT NULL DEFAULT 0,
    stage2_skipped_unchanged  INTEGER NOT NULL DEFAULT 0,
    stage3_checks             INTEGER NOT NULL DEFAULT 0,
    bytes_scanned             INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS observations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             TEXT NOT NULL REFERENCES runs(run_id),
    observed_at        TEXT NOT NULL,
    bucket_date        TEXT,
    graph_name         TEXT NOT NULL,
    object_id          TEXT NOT NULL,
    field_name         TEXT,
    upstream_object_id TEXT,
    metric             TEXT NOT NULL,
    value              REAL,
    distribution_json  TEXT,
    origin             TEXT NOT NULL,
    is_estimate        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_obs_series
    ON observations (graph_name, object_id, field_name, metric, bucket_date, observed_at);

CREATE TABLE IF NOT EXISTS ignored_windows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id   TEXT NOT NULL,
    metric      TEXT,
    bucket_date TEXT NOT NULL,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS object_state (
    graph_name       TEXT NOT NULL,
    object_id        TEXT NOT NULL,
    version_token    TEXT,
    last_modified_at TEXT,
    last_observed_at TEXT NOT NULL,
    coverage_json    TEXT NOT NULL,
    PRIMARY KEY (graph_name, object_id)
);

CREATE TABLE IF NOT EXISTS conservation_results (
    graph_name         TEXT NOT NULL,
    object_id          TEXT NOT NULL,
    upstream_object_id TEXT NOT NULL,
    field_name         TEXT NOT NULL,
    bucket_date        TEXT NOT NULL,
    mass_ratio         REAL NOT NULL,
    breached           INTEGER NOT NULL DEFAULT 0,
    details_json       TEXT NOT NULL,
    observed_at        TEXT NOT NULL,
    PRIMARY KEY (graph_name, object_id, upstream_object_id, field_name)
);
"""

_RUN_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("duration_ms", "REAL NOT NULL DEFAULT 0.0"),
    ("stage1_objects", "INTEGER NOT NULL DEFAULT 0"),
    ("stage2_objects", "INTEGER NOT NULL DEFAULT 0"),
    ("stage2_skipped_unchanged", "INTEGER NOT NULL DEFAULT 0"),
    ("stage3_checks", "INTEGER NOT NULL DEFAULT 0"),
    ("bytes_scanned", "INTEGER NOT NULL DEFAULT 0"),
)

# `axis_signature` is the resolved `time_field|time_encoding` of an object; `axis_since_id` is the
# last observation id recorded before it changed. Bucketed history from an earlier axis is not
# comparable (a YYYY-MM column read as ISO dates yields empty daily buckets), so baselines and the
# Pulse only use later observations. Ids, not timestamps: `--as-of` runs share one observed_at.
_OBJECT_STATE_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("axis_signature", "TEXT"),
    ("axis_since_id", "INTEGER"),
    # As-of day of the last Stage 2 sketch: a month grain re-reads once after its month closed.
    ("sketched_on", "TEXT"),
)

# The previous signature of rows written before `axis_signature` existed comes from coverage_json.
_PREVIOUS_AXIS_SQL = (
    "COALESCE(object_state.axis_signature, "
    "json_extract(object_state.coverage_json, '$.time_axis') || '|' || "
    "json_extract(object_state.coverage_json, '$.time_encoding'))"
)


def _axis_signature(cov: CoverageEntry) -> str | None:
    """The axis of freshly sketched Stage 2 windows; None keeps the stored signature.

    Skipped, budget-capped or metadata-only entries did not record windows on their axis, so
    they must not advance it: the next run has to keep bypassing the change gate.
    """
    if not cov.time_axis or not cov.time_encoding:
        return None
    if cov.status != "observed" or cov.stage2_skipped or cov.depth in {"off", "L0"}:
        return None
    return f"{cov.time_axis}|{cov.time_encoding}"


class ObservationStore:
    """Local filesystem store under `<state_root>/anomaly/` (never writes `.tarel/graphs/`)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.db_path = directory / SKETCH_DB_NAME

    def _connect(self) -> sqlite3.Connection:
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.executescript(_SCHEMA)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        for col, ddl in _RUN_EXTRA_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
        state_cols = {row[1] for row in conn.execute("PRAGMA table_info(object_state)").fetchall()}
        for col, ddl in _OBJECT_STATE_EXTRA_COLUMNS:
            if col not in state_cols:
                conn.execute(f"ALTER TABLE object_state ADD COLUMN {col} {ddl}")
        return conn

    def _connect_ro(self) -> sqlite3.Connection | None:
        if not self.db_path.is_file():
            return None
        conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only = ON")
        return conn

    def load_version_tokens(self, graph_name: str) -> dict[str, tuple[str | None, str | None]]:
        """Return `{object_id: (version_token, last_modified_at)}` for change-gating Stage 2."""
        conn = self._connect_ro()
        if conn is None:
            return {}
        with closing(conn):
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "object_state" not in tables:
                return {}
            rows = conn.execute(
                "SELECT object_id, version_token, last_modified_at "
                "FROM object_state WHERE graph_name = ?",
                (graph_name,),
            ).fetchall()
            return {str(r[0]): (r[1], r[2]) for r in rows}

    def load_sketch_state(self, graph_name: str) -> dict[str, tuple[str | None, str | None]]:
        """Return `{object_id: (axis_signature, sketched_on)}` of the last Stage 2 windows.

        `axis_signature` is `time_field|time_encoding`; `sketched_on` the as-of day they were read.
        """
        conn = self._connect_ro()
        if conn is None:
            return {}
        with closing(conn):
            columns = {row[1] for row in conn.execute("PRAGMA table_info(object_state)")}
            if not columns:
                return {}
            stored = "axis_signature" if "axis_signature" in columns else "NULL"
            sketched = "sketched_on" if "sketched_on" in columns else "NULL"
            rows = conn.execute(
                f"SELECT object_id, COALESCE({stored}, "
                "json_extract(coverage_json, '$.time_axis') || '|' || "
                f"json_extract(coverage_json, '$.time_encoding')), {sketched} "
                "FROM object_state WHERE graph_name = ?",
                (graph_name,),
            ).fetchall()
        return {
            str(r[0]): (str(r[1]) if r[1] is not None else None, r[2] and str(r[2]))
            for r in rows
        }

    def load_latest_coverage(self, graphs: Sequence[str]) -> dict[tuple[str, str], dict[str, Any]]:
        """Return the latest recorded CoverageEntry payload per `(graph, object_id)`."""
        conn = self._connect_ro()
        if conn is None or not graphs:
            return {}
        with closing(conn):
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "object_state" not in tables:
                return {}
            placeholders = ", ".join("?" for _ in graphs)
            rows = conn.execute(
                f"SELECT graph_name, object_id, coverage_json FROM object_state "
                f"WHERE graph_name IN ({placeholders})",
                tuple(graphs),
            ).fetchall()
            result: dict[tuple[str, str], dict[str, Any]] = {}
            for graph_name, object_id, raw in rows:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    result[(str(graph_name), str(object_id))] = parsed
            return result

    def record_run(
        self,
        *,
        run_id: str,
        observed_at: str,
        graph_name: str,
        graph_revision: str,
        physical_revision: str,
        observations: Sequence[StoredObservation],
        state_updates: Sequence[tuple[str, str | None, str | None, CoverageEntry]],
        cost: RunCostSummary,
    ) -> int:
        with closing(self._connect()) as conn, conn:
            history_end_id = int(
                conn.execute("SELECT COALESCE(MAX(id), 0) FROM observations").fetchone()[0]
            )
            conn.execute(
                "INSERT INTO runs ("
                "run_id, observed_at, graph_name, graph_revision, physical_revision, "
                "duration_ms, stage1_objects, stage2_objects, stage2_skipped_unchanged, "
                "stage3_checks, bytes_scanned"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    observed_at,
                    graph_name,
                    graph_revision,
                    physical_revision,
                    cost.duration_ms,
                    cost.stage1_objects,
                    cost.stage2_objects,
                    cost.stage2_skipped_unchanged,
                    cost.stage3_checks,
                    cost.bytes_scanned,
                ),
            )
            if observations:
                conn.executemany(
                    "INSERT INTO observations ("
                    "run_id, observed_at, bucket_date, graph_name, object_id, field_name, "
                    "upstream_object_id, metric, value, distribution_json, origin, is_estimate"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            run_id,
                            observed_at,
                            item.bucket_date,
                            graph_name,
                            item.object_id,
                            item.field_name,
                            item.upstream_object_id,
                            item.metric,
                            item.value,
                            (
                                json.dumps(
                                    item.distribution,
                                    ensure_ascii=False,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                )
                                if item.distribution is not None
                                else None
                            ),
                            item.origin,
                            1 if item.is_estimate else 0,
                        )
                        for item in observations
                    ],
                )
            for object_id, token, last_mod, cov in state_updates:
                conn.execute(
                    "INSERT INTO object_state ("
                    "graph_name, object_id, version_token, last_modified_at, "
                    "last_observed_at, coverage_json, axis_signature, sketched_on"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(graph_name, object_id) DO UPDATE SET "
                    "version_token = COALESCE(excluded.version_token, "
                    "object_state.version_token), "
                    "last_modified_at = COALESCE(excluded.last_modified_at, "
                    "object_state.last_modified_at), "
                    "last_observed_at = excluded.last_observed_at, "
                    "coverage_json = excluded.coverage_json, "
                    "axis_since_id = CASE WHEN excluded.axis_signature IS NOT NULL "
                    f"AND {_PREVIOUS_AXIS_SQL} IS NOT NULL "
                    f"AND excluded.axis_signature != {_PREVIOUS_AXIS_SQL} "
                    "THEN ? ELSE object_state.axis_since_id END, "
                    "sketched_on = COALESCE(excluded.sketched_on, object_state.sketched_on), "
                    "axis_signature = COALESCE(excluded.axis_signature, "
                    f"{_PREVIOUS_AXIS_SQL})",
                    (
                        graph_name,
                        object_id,
                        token,
                        last_mod,
                        observed_at,
                        json.dumps(cov.to_dict(), ensure_ascii=False, sort_keys=True),
                        _axis_signature(cov),
                        observed_at[:10] if _axis_signature(cov) else None,
                        history_end_id,
                    ),
                )
        return len(observations)

    def append_to_run(
        self,
        *,
        run_id: str,
        observed_at: str,
        graph_name: str,
        observations: Sequence[StoredObservation],
        state_updates: Sequence[tuple[str, str | None, str | None, CoverageEntry]] = (),
        add_stage3_checks: int = 0,
    ) -> int:
        """Attach auxiliary stage observations/state to an existing logical run."""
        with closing(self._connect()) as conn, conn:
            if add_stage3_checks > 0:
                conn.execute(
                    "UPDATE runs SET stage3_checks = stage3_checks + ? "
                    "WHERE run_id = ? AND graph_name = ?",
                    (add_stage3_checks, run_id, graph_name),
                )
            if observations:
                conn.executemany(
                    "INSERT INTO observations ("
                    "run_id, observed_at, bucket_date, graph_name, object_id, field_name, "
                    "upstream_object_id, metric, value, distribution_json, origin, is_estimate"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            run_id,
                            observed_at,
                            item.bucket_date,
                            graph_name,
                            item.object_id,
                            item.field_name,
                            item.upstream_object_id,
                            item.metric,
                            item.value,
                            (
                                json.dumps(
                                    item.distribution,
                                    ensure_ascii=False,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                )
                                if item.distribution is not None
                                else None
                            ),
                            item.origin,
                            1 if item.is_estimate else 0,
                        )
                        for item in observations
                    ],
                )
            for object_id, _, _, cov in state_updates:
                conn.execute(
                    "UPDATE object_state SET coverage_json = ?, last_observed_at = ? "
                    "WHERE graph_name = ? AND object_id = ?",
                    (
                        json.dumps(cov.to_dict(), ensure_ascii=False, sort_keys=True),
                        observed_at,
                        graph_name,
                        object_id,
                    ),
                )
        return len(observations)

    def load_observations(
        self,
        graphs: Sequence[str],
    ) -> list[tuple[str, str, StoredObservation]]:
        """Load `(graph_name, run_id, StoredObservation)` ordered chronologically."""
        conn = self._connect_ro()
        if conn is None or not graphs:
            return []
        placeholders = ", ".join("?" for _ in graphs)
        with closing(conn):
            state_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(object_state)").fetchall()
            }
            # Bucketed history from before an object's time axis changed is not comparable.
            axis_filter = (
                "AND NOT (o.bucket_date IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM object_state s WHERE s.graph_name = o.graph_name "
                "AND s.object_id = o.object_id AND s.axis_since_id IS NOT NULL "
                "AND o.id <= s.axis_since_id)) "
                if "axis_since_id" in state_cols
                else ""
            )
            rows = conn.execute(
                f"SELECT o.graph_name, o.run_id, o.object_id, o.metric, o.value, o.origin, "
                f"o.bucket_date, o.field_name, o.upstream_object_id, o.distribution_json, "
                f"o.is_estimate FROM observations AS o "
                f"WHERE o.graph_name IN ({placeholders}) {axis_filter}ORDER BY o.id ASC",
                tuple(graphs),
            ).fetchall()
        result: list[tuple[str, str, StoredObservation]] = []
        for row in rows:
            dist: dict[str, float] | None = None
            if row[9] is not None:
                try:
                    raw = json.loads(row[9])
                    if isinstance(raw, dict):
                        dist = {str(k): float(v) for k, v in raw.items()}
                except json.JSONDecodeError:
                    dist = None
            result.append(
                (
                    str(row[0]),
                    str(row[1]),
                    StoredObservation(
                        object_id=str(row[2]),
                        metric=str(row[3]),
                        value=float(row[4]) if row[4] is not None else None,
                        origin=str(row[5]),
                        bucket_date=str(row[6]) if row[6] is not None else None,
                        field_name=str(row[7]) if row[7] is not None else None,
                        upstream_object_id=str(row[8]) if row[8] is not None else None,
                        distribution=dist,
                        is_estimate=bool(row[10]),
                    ),
                )
            )
        return result

    def load_latest_runs(
        self,
        graphs: Sequence[str],
    ) -> tuple[dict[str, str], dict[str, str | None], str | None, RunCostSummary | None]:
        """Return `(latest_run_id_by_graph, previous_phys_rev_by_graph, max_observed_at, cost)`."""
        conn = self._connect_ro()
        if conn is None or not graphs:
            return {}, {}, None, None
        placeholders = ", ".join("?" for _ in graphs)
        with closing(conn):
            cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            has_cost = "duration_ms" in cols
            select_cost = (
                ", duration_ms, stage1_objects, stage2_objects, stage2_skipped_unchanged, "
                "stage3_checks, bytes_scanned"
                if has_cost
                else ""
            )
            rows = conn.execute(
                f"SELECT graph_name, run_id, observed_at, physical_revision{select_cost} "
                f"FROM runs WHERE graph_name IN ({placeholders}) "
                f"ORDER BY observed_at ASC, rowid ASC",
                tuple(graphs),
            ).fetchall()
        latest_run: dict[str, str] = {}
        last_phys: dict[str, str] = {}
        prev_phys: dict[str, str | None] = {}
        latest_obs_at: str | None = None
        cost_by_graph: dict[str, RunCostSummary] = {}
        for row in rows:
            g = str(row[0])
            rid = str(row[1])
            obs_at = str(row[2])
            phys = str(row[3])
            if g in last_phys and last_phys[g] != phys:
                prev_phys[g] = last_phys[g]
            last_phys[g] = phys
            latest_run[g] = rid
            if latest_obs_at is None or obs_at > latest_obs_at:
                latest_obs_at = obs_at
            if has_cost:
                cost_by_graph[g] = RunCostSummary(
                    duration_ms=float(row[4] or 0.0),
                    stage1_objects=int(row[5] or 0),
                    stage2_objects=int(row[6] or 0),
                    stage2_skipped_unchanged=int(row[7] or 0),
                    stage3_checks=int(row[8] or 0),
                    bytes_scanned=int(row[9] or 0),
                )
        total_cost: RunCostSummary | None = None
        if cost_by_graph:
            total_cost = RunCostSummary(
                duration_ms=sum(c.duration_ms for c in cost_by_graph.values()),
                stage1_objects=sum(c.stage1_objects for c in cost_by_graph.values()),
                stage2_objects=sum(c.stage2_objects for c in cost_by_graph.values()),
                stage2_skipped_unchanged=sum(
                    c.stage2_skipped_unchanged for c in cost_by_graph.values()
                ),
                stage3_checks=sum(c.stage3_checks for c in cost_by_graph.values()),
                bytes_scanned=sum(c.bytes_scanned for c in cost_by_graph.values()),
            )
        return latest_run, prev_phys, latest_obs_at, total_cost

    def load_ignored(self) -> set[tuple[str, str | None, str]]:
        conn = self._connect_ro()
        if conn is None:
            return set()
        with closing(conn):
            rows = conn.execute(
                "SELECT object_id, metric, bucket_date FROM ignored_windows"
            ).fetchall()
            return {(str(r[0]), str(r[1]) if r[1] is not None else None, str(r[2])) for r in rows}

    def add_ignore(
        self,
        *,
        object_ids: Sequence[str],
        bucket_date: str,
        metric: str | None,
        reason: str,
        created_at: str,
    ) -> int:
        if not reason.strip():
            raise ObserveError("invalid_ignore", "Ignore reason must not be empty.")
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO ignored_windows (object_id, metric, bucket_date, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [(oid, metric, bucket_date, reason.strip(), created_at) for oid in object_ids],
            )
        return len(object_ids)

    def list_ignores(
        self,
        *,
        object_id: str | None = None,
        bucket_date: str | None = None,
    ) -> list[IgnoredWindow]:
        """List recorded ignored windows, optionally filtered by object or bucket date."""
        conn = self._connect_ro()
        if conn is None:
            return []
        clauses: list[str] = []
        params: list[object] = []
        if object_id is not None:
            clauses.append("object_id = ?")
            params.append(object_id)
        if bucket_date is not None:
            clauses.append("bucket_date = ?")
            params.append(bucket_date)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(conn):
            rows = conn.execute(
                f"SELECT id, object_id, metric, bucket_date, reason, created_at "
                f"FROM ignored_windows{where} ORDER BY id DESC",
                tuple(params),
            ).fetchall()
        return [
            IgnoredWindow(
                id=int(r[0]),
                object_id=str(r[1]),
                metric=str(r[2]) if r[2] is not None else None,
                bucket_date=str(r[3]),
                reason=str(r[4]),
                created_at=str(r[5]),
            )
            for r in rows
        ]

    def remove_ignore(
        self,
        *,
        object_id: str | None = None,
        bucket_date: str | None = None,
        metric: str | None = None,
        ignore_id: int | None = None,
    ) -> int:
        """Delete matching ignored-window rows and return how many were removed."""
        if ignore_id is None and object_id is None:
            raise ObserveError(
                "invalid_unignore",
                "Specify either ignore_id or object_id when removing an ignore window.",
            )
        if not self.db_path.is_file():
            return 0
        clauses: list[str] = []
        params: list[object] = []
        if ignore_id is not None:
            clauses.append("id = ?")
            params.append(ignore_id)
        if object_id is not None:
            clauses.append("object_id = ?")
            params.append(object_id)
        if bucket_date is not None:
            clauses.append("bucket_date = ?")
            params.append(bucket_date)
        if metric is not None:
            clauses.append("metric = ?")
            params.append(metric)
        where = " AND ".join(clauses)
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(f"DELETE FROM ignored_windows WHERE {where}", tuple(params))
            return int(cur.rowcount or 0)

    def record_conservation_outcomes(
        self,
        outcomes: Sequence[tuple[str, str, str, str, str, float, bool, dict[str, object]]],
        *,
        observed_at: str,
    ) -> None:
        if not outcomes:
            return
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO conservation_results ("
                "graph_name, object_id, upstream_object_id, field_name, bucket_date, "
                "mass_ratio, breached, details_json, observed_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(graph_name, object_id, upstream_object_id, field_name) "
                "DO UPDATE SET "
                "bucket_date = excluded.bucket_date, "
                "mass_ratio = excluded.mass_ratio, "
                "breached = excluded.breached, "
                "details_json = excluded.details_json, "
                "observed_at = excluded.observed_at",
                [
                    (
                        g,
                        oid,
                        up,
                        fld,
                        bdate,
                        ratio,
                        1 if breached else 0,
                        json.dumps(details, ensure_ascii=False, sort_keys=True),
                        observed_at,
                    )
                    for g, oid, up, fld, bdate, ratio, breached, details in outcomes
                ],
            )

    def remove_conservation_outcomes(
        self,
        *,
        graph_name: str,
        object_id: str,
        removed_specs: Sequence[tuple[str | None, str | None, str | None]] = (),
        remove_all: bool = False,
    ) -> int:
        """Delete retired conservation_results rows matching removed rule identities."""
        if not self.db_path.is_file():
            return 0
        with closing(self._connect()) as conn, conn:
            if remove_all:
                cur = conn.execute(
                    "DELETE FROM conservation_results WHERE graph_name = ? AND object_id = ?",
                    (graph_name, object_id),
                )
                return int(cur.rowcount or 0)
            deleted = 0
            for upstream_id, upstream_field, field_name in removed_specs:
                clauses = ["graph_name = ?", "object_id = ?"]
                params: list[object] = [graph_name, object_id]
                if upstream_id is not None:
                    clauses.append("upstream_object_id = ?")
                    params.append(upstream_id)
                if field_name is not None:
                    clauses.append("field_name = ?")
                    params.append(field_name)
                rows = conn.execute(
                    f"SELECT upstream_object_id, field_name, details_json "
                    f"FROM conservation_results WHERE {' AND '.join(clauses)}",
                    tuple(params),
                ).fetchall()
                for row_up, row_field, raw_details in rows:
                    if upstream_field is not None:
                        try:
                            details = json.loads(raw_details)
                        except json.JSONDecodeError:
                            details = {}
                        stored_up_field = (
                            details.get("upstream_field") if isinstance(details, dict) else None
                        )
                        if stored_up_field is not None and stored_up_field != upstream_field:
                            continue
                    cur = conn.execute(
                        "DELETE FROM conservation_results "
                        "WHERE graph_name = ? AND object_id = ? "
                        "AND upstream_object_id = ? AND field_name = ?",
                        (graph_name, object_id, row_up, row_field),
                    )
                    deleted += int(cur.rowcount or 0)
            return deleted

    def load_conservation_breaches(
        self,
        graphs: Sequence[str],
    ) -> list[tuple[str, str | None, str | None, float, dict[str, Any]]]:
        """Return active conservation breaches `(object_id, field, upstream, ratio, details)`."""
        conn = self._connect_ro()
        if conn is None or not graphs:
            return []
        with closing(conn):
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "conservation_results" not in tables:
                return []
            placeholders = ", ".join("?" for _ in graphs)
            rows = conn.execute(
                f"SELECT object_id, field_name, upstream_object_id, mass_ratio, details_json "
                f"FROM conservation_results "
                f"WHERE breached = 1 AND graph_name IN ({placeholders})",
                tuple(graphs),
            ).fetchall()
        out: list[tuple[str, str | None, str | None, float, dict[str, Any]]] = []
        for oid, fld, up, ratio, raw in rows:
            try:
                details = json.loads(raw)
            except json.JSONDecodeError:
                details = {}
            out.append(
                (
                    str(oid),
                    str(fld) if fld else None,
                    str(up) if up else None,
                    float(ratio),
                    details if isinstance(details, dict) else {},
                )
            )
        return out

    def write_signals_sidecar(
        self,
        *,
        graph_name: str,
        graph_revision: str,
        physical_revision: str,
        observed_at: str,
        coverage: CoverageLedger,
        cost: RunCostSummary | None,
        pulse: Iterable[PulseEntry],
        findings: Iterable[Finding],
        edge_shifts: Sequence[dict[str, object]],
    ) -> Path:
        """Atomically write `<state_root>/anomaly/<graph>.signals.json` (v0.2 contract)."""
        if "/" in graph_name or "\\" in graph_name or ".." in graph_name or not graph_name:
            raise ObserveError("invalid_graph_name", f"Unsafe graph name: {graph_name!r}")
        findings_by_obj: dict[str, list[dict[str, object]]] = {}
        for item in findings:
            findings_by_obj.setdefault(item.object_id, []).append(
                {
                    "category": item.category,
                    "details": item.details,
                    "distribution_comparison": item.distribution_comparison,
                    "downstream_affected": list(item.downstream_affected),
                    "evidence_sql": item.evidence_sql,
                    "field": item.field,
                    "finding_id": item.finding_id,
                    "rule": item.rule,
                    "severity": item.severity,
                    "summary": item.summary,
                }
            )
        objects_payload: dict[str, object] = {}
        for entry in pulse:
            if entry.graph != graph_name:
                continue
            objects_payload[entry.object_id] = {
                "active_findings": findings_by_obj.get(entry.object_id, []),
                "coverage_reason": entry.coverage_reason,
                "coverage_status": entry.coverage_status,
                "delta_7d_pct": entry.delta_7d_pct,
                "depth": entry.depth,
                "expected_range": (
                    [entry.expected_range[0], entry.expected_range[1]]
                    if entry.expected_range is not None
                    else None
                ),
                "is_estimate": entry.is_estimate,
                "observed_rows": entry.rows,
                "origin": entry.origin,
                "schema_change_report": entry.schema_change_report,
                "sparkline_14d": list(entry.sparkline_14d),
                "state": entry.state,
            }
        payload: dict[str, object] = {
            "contract_version": OBSERVE_SIGNALS_CONTRACT_VERSION,
            "cost": cost.to_dict() if cost is not None else None,
            "coverage": coverage.to_dict(),
            "edge_shifts": list(edge_shifts),
            "graph": graph_name,
            "graph_revision": graph_revision,
            "observed_at": observed_at,
            "objects": objects_payload,
            "physical_revision": physical_revision,
        }
        path = self.directory / f"{graph_name}.signals.json"
        text = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        write_atomic(path, text, prefix=".signals-", lock_root=self.directory.parent)
        return path
