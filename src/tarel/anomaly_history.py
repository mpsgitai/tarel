"""Read-only access to TAREL Anomaly's ``sketches.sqlite`` time memory for the pulse page.

TAREL never writes this store and never imports ``tarel_anomaly``. The store is opened with
SQLite's ``mode=ro`` and ``query_only`` only when the browser was started with ``--anomaly``.
When the store is missing, the page falls back to the 14-day sparkline of the
``<graph>.signals.json`` sidecars and says so (``source: "signals"``).

Read contract (``tarel.anomaly.sketches`` as written by TAREL Anomaly): tables ``runs``,
``observations`` and ``ignored_windows`` with the columns in ``_REQUIRED_COLUMNS``. Later runs
supersede earlier observations of the same bucket; the highest ``observations.id`` wins.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from tarel.anomaly_signals import AnomalySignalsError, LoadedAnomalySignals, ObjectAnomalySignal

PULSE_CONTRACT_VERSION = "tarel.anomaly.pulse.v0.1"
SKETCH_STORE_NAME = "sketches.sqlite"
DEFAULT_PULSE_DAYS = 90
MAX_PULSE_DAYS = 3660
MAX_PULSE_ROWS = 250_000
FIELD_METRICS = ("null_rate", "distinct", "p10", "p50", "p90", "sum")

_REQUIRED_COLUMNS = {
    "runs": {"run_id", "observed_at", "graph_name", "graph_revision", "physical_revision"},
    "observations": {
        "id", "run_id", "observed_at", "bucket_date", "graph_name", "object_id", "field_name",
        "upstream_object_id", "metric", "value", "distribution_json", "origin", "is_estimate",
    },
    "ignored_windows": {"object_id", "metric", "bucket_date", "reason"},
}

ObjectKey = tuple[str, str]  # (graph, object_id)
# graph, object, field, upstream, metric, bucket, value, distribution_json, origin, is_estimate
_Row = tuple[str, str, str | None, str | None, str, str, float | None, str | None, str, int]


def parse_pulse_days(raw: str | None) -> int | None:
    """``None`` means all history; otherwise a bounded day count."""
    if raw is None or raw == "":
        return DEFAULT_PULSE_DAYS
    if raw == "all":
        return None
    try:
        days = int(raw)
    except ValueError as exc:
        raise AnomalySignalsError(
            "invalid_pulse_window", "days must be a number or 'all'."
        ) from exc
    if not 1 <= days <= MAX_PULSE_DAYS:
        raise AnomalySignalsError(
            "invalid_pulse_window", f"days must be between 1 and {MAX_PULSE_DAYS}."
        )
    return days


def pulse_overview(
    anomaly_dir: Path,
    objects: Mapping[ObjectKey, Mapping[str, object]],
    signals: LoadedAnomalySignals,
    *,
    days: int | None,
) -> dict[str, object]:
    """Row-volume series for every in-scope object that has anomaly data."""
    store = anomaly_dir / SKETCH_STORE_NAME
    series: dict[ObjectKey, list[list[object]]] = {}
    snapshots: dict[ObjectKey, list[list[object]]] = {}
    tracked: dict[ObjectKey, set[str]] = {}
    window: tuple[str | None, str | None] = (None, None)
    truncated = False
    if store.is_file():
        with closing(_connect(store)) as connection:
            cutoff, latest = _window(connection, days)
            window = (cutoff, latest)
            # Scope is applied in SQL before the cap, so out-of-scope objects in a shared store
            # can neither crowd out in-scope history nor mark it truncated.
            rows, truncated = _latest_buckets(
                connection, cutoff, metric="rows", table_level=True, scope=objects.keys()
            )
            for graph, object_id, _, _, _, bucket, value, _, _, _ in rows:
                if (graph, object_id) in objects:
                    series.setdefault((graph, object_id), []).append([bucket, value])
            snapshot_rows, snapshots_truncated = _snapshots(
                connection, cutoff, scope=objects.keys()
            )
            truncated = truncated or snapshots_truncated
            for graph, object_id, observed_at, value, estimate in snapshot_rows:
                if (graph, object_id) in objects:
                    snapshots.setdefault((graph, object_id), []).append(
                        [observed_at, value, bool(estimate)]
                    )
            for graph, object_id, field, upstream, metric in connection.execute(
                "SELECT DISTINCT graph_name, object_id, field_name, upstream_object_id, metric "
                "FROM observations WHERE bucket_date IS NULL OR ? IS NULL OR bucket_date >= ?",
                (cutoff, cutoff),
            ):
                if (graph, object_id) in objects:
                    tracked.setdefault((graph, object_id), set()).add(
                        ":".join(part for part in (metric, field, upstream) if part)
                    )
    source = "sketches" if store.is_file() else "signals"
    entries = []
    for key in sorted(objects, key=lambda item: (item[0], str(objects[item].get("label")))):
        signal = _signal(signals, key)
        points = series.get(key) or ([] if store.is_file() else _sparkline_points(signals, key))
        if not points and not snapshots.get(key) and signal is None:
            continue
        entries.append({
            **_identity(key, objects[key]),
            **_signal_summary(signal, signals, key),
            "metrics_tracked": len(tracked.get(key, ())),
            "points": points,
            "snapshots": snapshots.get(key, []),
        })
    coverage = _aggregate_coverage(signals)
    return {
        "contract_version": PULSE_CONTRACT_VERSION,
        "coverage": coverage,
        "source": source,
        "window": {"days": days, "from": window[0], "to": window[1]},
        "truncated": truncated,
        "objects": entries,
        "untracked_objects": len(objects) - len(entries),
        "stale_graphs": list(signals.stale_graphs),
        "missing_graphs": list(signals.missing_graphs),
        "observed_at": signals.latest_observed_at,
    }


def pulse_object(
    anomaly_dir: Path,
    key: ObjectKey,
    objects: Mapping[ObjectKey, Mapping[str, object]],
    signals: LoadedAnomalySignals,
    *,
    days: int | None,
) -> dict[str, object]:
    """Every stored metric of one in-scope object, aligned on one time axis."""
    graph, object_id = key
    store = anomaly_dir / SKETCH_STORE_NAME
    signal = _signal(signals, key)
    payload: dict[str, object] = {
        "contract_version": PULSE_CONTRACT_VERSION,
        **_identity(key, objects[key]),
        **_signal_summary(signal, signals, key),
        "findings": [item.to_dict() for item in signal.active_findings] if signal else [],
        "source": "sketches" if store.is_file() else "signals",
        "rows": [],
        "snapshots": [],
        "lineage": [],
        "fields": [],
        "categories": [],
        "ignored": [],
        "schema_changes": [],
        "truncated": False,
        "window": {"days": days, "from": None, "to": None},
    }
    if not store.is_file():
        payload["rows"] = _sparkline_points(signals, key)
        return payload
    with closing(_connect(store)) as connection:
        cutoff, latest = _window(connection, days)
        payload["window"] = {"days": days, "from": cutoff, "to": latest}
        rows, truncated = _latest_buckets(connection, cutoff, graph=graph, object_id=object_id)
        payload["truncated"] = truncated
        row_points: list[list[object]] = []
        lineage: dict[str, list[list[object]]] = {}
        fields: dict[str, dict[str, list[list[object]]]] = {}
        categories: dict[str, list[list[object]]] = {}
        origins: set[str] = set()
        for _, _, field, upstream, metric, bucket, value, distribution, origin, _ in rows:
            origins.add(origin)
            if metric == "rows" and field is None and upstream is None:
                row_points.append([bucket, value])
            elif metric == "lineage_ratio" and upstream:
                lineage.setdefault(upstream, []).append([bucket, value])
            elif metric == "category_dist" and field and distribution:
                categories.setdefault(field, []).append([bucket, _distribution(distribution)])
            elif metric in FIELD_METRICS and field:
                fields.setdefault(field, {}).setdefault(metric, []).append([bucket, value])
        payload["rows"] = row_points
        payload["origins"] = sorted(origins)
        payload["lineage"] = [
            {
                "upstream_object_id": upstream,
                "upstream": _label_for(objects, upstream, graph),
                "points": points,
            }
            for upstream, points in sorted(lineage.items())
        ]
        payload["fields"] = [
            {"field": field, "metrics": metrics} for field, metrics in sorted(fields.items())
        ]
        payload["categories"] = [
            {"field": field, "points": points} for field, points in sorted(categories.items())
        ]
        snapshot_rows, snapshots_truncated = _snapshots(connection, cutoff, key)
        payload["truncated"] = truncated or snapshots_truncated
        payload["snapshots"] = [
            [observed_at, value, bool(estimate)]
            for _, _, observed_at, value, estimate in snapshot_rows
        ]
        payload["ignored"] = [
            {"bucket_date": bucket, "metric": metric, "reason": reason}
            for bucket, metric, reason in connection.execute(
                "SELECT bucket_date, metric, reason FROM ignored_windows WHERE object_id = ? "
                "AND (? IS NULL OR bucket_date >= ?) ORDER BY bucket_date",
                (object_id, cutoff, cutoff),
            )
        ]
        payload["schema_changes"] = _schema_changes(connection, graph, cutoff)
    return payload


def _connect(path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        connection.execute("PRAGMA query_only = ON")
        tables = {
            name: {row[1] for row in connection.execute(f"PRAGMA table_info({name})")}
            for name in _REQUIRED_COLUMNS
        }
    except sqlite3.Error as exc:
        raise AnomalySignalsError(
            "invalid_anomaly_sketches",
            f"Anomaly sketch store could not be read ({type(exc).__name__}).",
        ) from exc
    missing = [
        f"{table}.{column}"
        for table, columns in _REQUIRED_COLUMNS.items()
        for column in sorted(columns - tables[table])
    ]
    if missing:
        connection.close()
        raise AnomalySignalsError(
            "unsupported_anomaly_sketches",
            f"Anomaly sketch store lacks required columns: {', '.join(missing[:5])}.",
        )
    return connection


def _window(connection: sqlite3.Connection, days: int | None) -> tuple[str | None, str | None]:
    # The window ends at the newest dated bucket or snapshot run, whichever is later, so
    # tables without a date column stay inside the shared chart domain in mixed stores.
    newest_bucket, newest_snapshot = connection.execute(
        "SELECT MAX(bucket_date), MAX(CASE WHEN bucket_date IS NULL "
        "THEN substr(observed_at, 1, 10) END) FROM observations"
    ).fetchone()
    candidates = [value for value in (newest_bucket, newest_snapshot) if value is not None]
    latest = max(candidates) if candidates else None
    if latest is None or days is None:
        return None, latest
    cutoff = date.fromisoformat(latest) - timedelta(days=days - 1)
    return cutoff.isoformat(), latest


def _latest_buckets(
    connection: sqlite3.Connection,
    cutoff: str | None,
    *,
    graph: str | None = None,
    object_id: str | None = None,
    metric: str | None = None,
    table_level: bool = False,
    scope: Collection[ObjectKey] | None = None,
) -> tuple[list[_Row], bool]:
    filters = ["bucket_date IS NOT NULL", "(? IS NULL OR bucket_date >= ?)"]
    params: list[object] = [cutoff, cutoff]
    if scope is not None:
        filters.append(_SCOPE_FILTER)
        params.append(_scope_param(scope))
    if graph is not None:
        filters.append("graph_name = ? AND object_id = ?")
        params += [graph, object_id]
    if metric is not None:
        filters.append("metric = ?")
        params.append(metric)
    if table_level:
        filters.append("field_name IS NULL AND upstream_object_id IS NULL")
    if _has_axis_since(connection):
        filters.append(_SAME_AXIS_FILTER)
    rows: list[_Row] = connection.execute(
        "SELECT graph_name, object_id, field_name, upstream_object_id, metric, bucket_date, "
        "value, distribution_json, origin, is_estimate FROM observations WHERE id IN ("
        "SELECT MAX(id) FROM observations WHERE " + " AND ".join(filters) + " GROUP BY "
        "graph_name, object_id, field_name, upstream_object_id, metric, bucket_date) "
        "ORDER BY bucket_date DESC, id DESC LIMIT ?",
        (*params, MAX_PULSE_ROWS + 1),
    ).fetchall()
    # Keep the newest buckets when truncating, then plot them in chronological order.
    return rows[:MAX_PULSE_ROWS][::-1], len(rows) > MAX_PULSE_ROWS


def _snapshots(
    connection: sqlite3.Connection,
    cutoff: str | None,
    key: ObjectKey | None = None,
    scope: Collection[ObjectKey] | None = None,
) -> tuple[list[tuple[str, str, str, float, int]], bool]:
    """Table-level row totals per run, bounded by the same window and response cap."""
    filters = [
        "bucket_date IS NULL", "metric = 'rows'", "field_name IS NULL",
        "upstream_object_id IS NULL", "(? IS NULL OR substr(observed_at, 1, 10) >= ?)",
    ]
    params: list[object] = [cutoff, cutoff]
    if scope is not None:
        filters.append(_SCOPE_FILTER)
        params.append(_scope_param(scope))
    if key is not None:
        filters.append("graph_name = ? AND object_id = ?")
        params += list(key)
    rows: list[tuple[str, str, str, float, int]] = connection.execute(
        "SELECT graph_name, object_id, observed_at, value, is_estimate FROM observations "
        "WHERE " + " AND ".join(filters) + " ORDER BY observed_at DESC, id DESC LIMIT ?",
        (*params, MAX_PULSE_ROWS + 1),
    ).fetchall()
    return rows[:MAX_PULSE_ROWS][::-1], len(rows) > MAX_PULSE_ROWS


# Buckets recorded before an object's time axis changed (see ObservationStore) are not plotted.
_SAME_AXIS_FILTER = (
    "NOT EXISTS (SELECT 1 FROM object_state AS s WHERE s.graph_name = observations.graph_name "
    "AND s.object_id = observations.object_id AND s.axis_since_id IS NOT NULL "
    "AND observations.id <= s.axis_since_id)"
)


def _has_axis_since(connection: sqlite3.Connection) -> bool:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(object_state)")}
    return "axis_since_id" in columns


# One JSON array parameter instead of thousands of bound variables; query_only forbids temp tables.
_SCOPE_FILTER = "graph_name || char(31) || object_id IN (SELECT value FROM json_each(?))"


def _scope_param(scope: Collection[ObjectKey]) -> str:
    return json.dumps([f"{graph}\x1f{object_id}" for graph, object_id in scope])


def _schema_changes(
    connection: sqlite3.Connection, graph: str, cutoff: str | None
) -> list[dict[str, object]]:
    changes = []
    previous: str | None = None
    # Physical revision only: annotation edits change graph_revision but not the schema.
    for observed_at, revision in connection.execute(
        "SELECT observed_at, physical_revision FROM runs WHERE graph_name = ? "
        "ORDER BY observed_at, run_id",
        (graph,),
    ):
        if previous is not None and revision != previous and (
            cutoff is None or observed_at[:10] >= cutoff
        ):
            changes.append({"observed_at": observed_at, "before": previous, "after": revision})
        previous = revision
    return changes


def _distribution(raw: str) -> dict[str, float]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): float(value) for key, value in data.items() if isinstance(value, int | float)
    }


def _signal(signals: LoadedAnomalySignals, key: ObjectKey) -> ObjectAnomalySignal | None:
    signal_file = signals.files.get(key[0])
    return signal_file.objects.get(key[1]) if signal_file is not None else None


def _signal_summary(
    signal: ObjectAnomalySignal | None, signals: LoadedAnomalySignals, key: ObjectKey
) -> dict[str, object]:
    signal_file = signals.files.get(key[0])
    if signal is None or signal_file is None:
        return {"state": None, "delta_7d_pct": None, "expected_range": None,
                "finding_count": 0, "stale": False, "coverage_status": None,
                "coverage_reason": None, "depth": None}
    return {
        "state": signal.state,
        "delta_7d_pct": signal.delta_7d_pct,
        "expected_range": list(signal.expected_range) if signal.expected_range else None,
        "finding_count": len(signal.active_findings),
        "stale": signal_file.stale,
        "coverage_status": signal.coverage_status,
        "coverage_reason": signal.coverage_reason,
        "depth": signal.depth,
    }


def _aggregate_coverage(signals: LoadedAnomalySignals) -> dict[str, object] | None:
    total = observed = degraded = blind = 0
    by_depth: dict[str, int] = {}
    degraded_reasons: dict[str, int] = {}
    blind_reasons: dict[str, int] = {}
    found = False
    for sfile in signals.files.values():
        cov = sfile.coverage
        if not isinstance(cov, dict):
            continue
        found = True
        total += int(cov.get("total") or 0)  # type: ignore[call-overload]
        observed += int(cov.get("observed") or 0)  # type: ignore[call-overload]
        degraded += int(cov.get("degraded") or 0)  # type: ignore[call-overload]
        blind += int(cov.get("blind") or 0)  # type: ignore[call-overload]
        raw_d = cov.get("by_depth")
        if isinstance(raw_d, dict):
            for k, v in raw_d.items():
                by_depth[str(k)] = by_depth.get(str(k), 0) + int(v or 0)
        raw_dr = cov.get("degraded_reasons")
        if isinstance(raw_dr, dict):
            for k, v in raw_dr.items():
                degraded_reasons[str(k)] = degraded_reasons.get(str(k), 0) + int(v or 0)
        raw_br = cov.get("blind_reasons")
        if isinstance(raw_br, dict):
            for k, v in raw_br.items():
                blind_reasons[str(k)] = blind_reasons.get(str(k), 0) + int(v or 0)
    if not found:
        return None
    return {
        "blind": blind,
        "blind_reasons": dict(sorted(blind_reasons.items())),
        "by_depth": dict(sorted(by_depth.items())),
        "degraded": degraded,
        "degraded_reasons": dict(sorted(degraded_reasons.items())),
        "observed": observed,
        "observed_pct": round(100.0 * observed / total, 1) if total else 0.0,
        "total": total,
    }


def _sparkline_points(signals: LoadedAnomalySignals, key: ObjectKey) -> list[list[object]]:
    signal_file = signals.files.get(key[0])
    signal = _signal(signals, key)
    if signal is None or signal_file is None or not signal_file.observed_at:
        return []
    end = date.fromisoformat(signal_file.observed_at[:10])
    count = len(signal.sparkline_14d)
    return [
        [(end - timedelta(days=count - 1 - index)).isoformat(), value]
        for index, value in enumerate(signal.sparkline_14d)
    ]


def _identity(key: ObjectKey, info: Mapping[str, object]) -> dict[str, object]:
    return {
        "graph": key[0],
        "object_id": key[1],
        "id": info.get("id"),
        "label": info.get("label") or key[1],
        "type": info.get("type"),
    }


def _label_for(
    objects: Mapping[ObjectKey, Mapping[str, object]], object_id: str, home: str
) -> str:
    for (graph, candidate), info in objects.items():
        if candidate == object_id and graph == home:
            return str(info.get("label") or object_id)
    for (_, candidate), info in objects.items():
        if candidate == object_id:
            return str(info.get("label") or object_id)
    return object_id
