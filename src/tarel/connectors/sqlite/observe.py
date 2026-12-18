"""Read-only Stage 1 & Stage 2 observation routines for the SQLite connector."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from tarel.connectors.contracts import ConnectorFailure
from tarel.connectors.observe_contracts import (
    CheckBucketValue,
    ObjectMetadataSnapshot,
    ObserveCheckRequest,
    ObserveCheckResult,
    ObserveColumnSpec,
    ObserveMetadataRequest,
    ObserveMetadataResult,
    ObserveWindowRequest,
    ObserveWindowResult,
    WindowObservationPoint,
    bucket_period_end,
    next_month,
    window_bucket_days,
    window_start,
)

_TOP_K = 8
_MAX_SMALL_DOMAIN = 20
_QUANTILES: tuple[tuple[str, float], ...] = (("p10", 0.1), ("p50", 0.5), ("p90", 0.9))


def _sqlite_version_token(path: Path, st: os.stat_result) -> tuple[str, str]:
    """Build an O(1) version token covering main db, WAL frames, and SHM wal-index header."""
    latest_mtime = st.st_mtime
    parts = [f"m:{st.st_mtime_ns}:{st.st_size}"]
    wal_path = Path(f"{path}-wal")
    try:
        wal_st = wal_path.stat()
        latest_mtime = max(latest_mtime, wal_st.st_mtime)
        h = hashlib.sha256()
        with wal_path.open("rb") as fh:
            h.update(fh.read(32))
            if wal_st.st_size > 32:
                fh.seek(max(32, wal_st.st_size - 64))
                h.update(fh.read(64))
        parts.append(f"w:{wal_st.st_mtime_ns}:{wal_st.st_size}:{h.hexdigest()[:12]}")
    except OSError:
        pass
    shm_path = Path(f"{path}-shm")
    try:
        shm_st = shm_path.stat()
        latest_mtime = max(latest_mtime, shm_st.st_mtime)
        # Only the first wal-index header copy (bytes 0-47: iChange, mxFrame, nPage,
        # checksums, salts) changes on commit. Readers update the read marks at
        # offset 96+ and the file mtime, so neither may enter the token, or every
        # read-only observation (including TAREL's own Stage 2) would defeat the gate.
        with shm_path.open("rb") as fh:
            shm_hdr = fh.read(48)
        shm_digest = hashlib.sha256(shm_hdr).hexdigest()[:12]
        parts.append(f"s:{shm_digest}")
    except OSError:
        pass
    last_mod = datetime.fromtimestamp(latest_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return "|".join(parts), last_mod


def sqlite_observe_metadata(
    connector_name: str,
    path: Path,
    request: ObserveMetadataRequest,
) -> ObserveMetadataResult:
    """Stage 1 zero-table-scan (or stat1/local count) pulse for SQLite objects."""
    started = time.perf_counter()
    try:
        st = path.stat()
    except OSError as exc:
        raise ConnectorFailure(
            "connection_failed",
            f"SQLite file could not be inspected ({type(exc).__name__}).",
        ) from exc

    file_token, last_mod = _sqlite_version_token(path, st)
    snapshots: list[ObjectMetadataSnapshot] = []
    try:
        with closing(_connect_ro(path)) as conn:
            schema_ver = int(conn.execute("PRAGMA schema_version").fetchone()[0])
            file_token = f"{file_token}:sv{schema_ver}"
            kinds = {
                str(row[0]): str(row[1])
                for row in conn.execute(
                    "SELECT name, type FROM sqlite_schema "
                    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            stat1_rows = _load_sqlite_stat1(conn)
            for ref in request.objects:
                if ref.namespace not in ("main", ""):
                    continue
                actual_kind = kinds.get(ref.object_name)
                if actual_kind is None:
                    snapshots.append(
                        ObjectMetadataSnapshot(
                            namespace=ref.namespace or "main",
                            object_name=ref.object_name,
                            kind=ref.kind,
                            row_count=None,
                            byte_size=st.st_size,
                            version_token=None,
                            last_modified_at=last_mod,
                            origin="catalog_stats",
                            is_estimate=True,
                            note="object_not_found",
                        )
                    )
                    continue
                if actual_kind == "view":
                    # Never auto-COUNT(*) virtual views in Stage 1.
                    snapshots.append(
                        ObjectMetadataSnapshot(
                            namespace=ref.namespace or "main",
                            object_name=ref.object_name,
                            kind="view",
                            row_count=None,
                            byte_size=None,
                            version_token=file_token,
                            last_modified_at=last_mod,
                            origin="catalog_stats",
                            is_estimate=True,
                            note="virtual_view",
                        )
                    )
                    continue
                if ref.object_name in stat1_rows:
                    est_rows = stat1_rows[ref.object_name]
                    snapshots.append(
                        ObjectMetadataSnapshot(
                            namespace=ref.namespace or "main",
                            object_name=ref.object_name,
                            kind="table",
                            row_count=est_rows,
                            byte_size=st.st_size,
                            version_token=f"{file_token}:{est_rows}",
                            last_modified_at=last_mod,
                            origin="catalog_stats",
                            is_estimate=True,
                        )
                    )
                elif request.allow_aggregate_fallback:
                    exact_rows = int(
                        conn.execute(f"SELECT COUNT(*) FROM {_quote(ref.object_name)}").fetchone()[
                            0
                        ]
                    )
                    snapshots.append(
                        ObjectMetadataSnapshot(
                            namespace=ref.namespace or "main",
                            object_name=ref.object_name,
                            kind="table",
                            row_count=exact_rows,
                            byte_size=st.st_size,
                            version_token=f"{file_token}:{exact_rows}",
                            last_modified_at=last_mod,
                            origin="window_query",
                            is_estimate=False,
                        )
                    )
                else:
                    # Metadata-only mode: never run COUNT(*) when sqlite_stat1 is absent.
                    snapshots.append(
                        ObjectMetadataSnapshot(
                            namespace=ref.namespace or "main",
                            object_name=ref.object_name,
                            kind="table",
                            row_count=None,
                            byte_size=st.st_size,
                            version_token=file_token,
                            last_modified_at=last_mod,
                            origin="catalog_stats",
                            is_estimate=True,
                            note="no_catalog_stats",
                        )
                    )
    except ConnectorFailure:
        raise
    except sqlite3.Error as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQLite observe_metadata failed ({type(exc).__name__}).",
        ) from exc

    return ObserveMetadataResult(
        connector=connector_name,
        catalog=request.database or path.stem,
        snapshots=tuple(snapshots),
        duration_ms=(time.perf_counter() - started) * 1000.0,
    )


def sqlite_observe_window(
    connector_name: str,
    path: Path,
    request: ObserveWindowRequest,
) -> ObserveWindowResult:
    """Stage 2 bounded sargable window sketch for one SQLite object."""
    started = time.perf_counter()
    if request.time_axis is None:
        return ObserveWindowResult(
            connector=connector_name,
            catalog=request.database or path.stem,
            namespace=request.namespace,
            object_name=request.object_name,
            points=(),
            origin="window_query",
            is_estimate=False,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            columns_sampled=0,
            columns_total=len(request.columns),
            note="no_time_axis",
        )

    axis = request.time_axis
    as_of_date = date.fromisoformat(request.as_of)
    last_date = date.fromisoformat(axis.end_date)
    first_date = window_start(date.fromisoformat(axis.start_date), last_date, axis.encoding)

    eligible_cols = [c for c in request.columns if c.name != axis.field]
    sampled_cols = eligible_cols[: max(1, request.max_columns)] if eligible_cols else []
    q_table = _quote(request.object_name)
    q_date = _quote(axis.field)
    bucket_expr = _sqlite_bucket_expr(q_date, axis.encoding)
    where_sql, where_params = _sqlite_range_predicate(q_date, axis.encoding, first_date, last_date)
    upto_sql, upto_param = _sqlite_upto_predicate(q_date, axis.encoding, last_date)

    points: list[WindowObservationPoint] = []
    try:
        with closing(_connect_ro(path)) as conn:
            latest_raw = conn.execute(
                f"SELECT MAX({bucket_expr}) FROM {q_table} WHERE {upto_sql}",
                (upto_param,),
            ).fetchone()[0]
            if latest_raw is not None:
                latest_day = _parse_day(latest_raw)
                if latest_day is not None:
                    latest_day = bucket_period_end(latest_day, axis.encoding, as_of_date)
                    observed_dt = datetime.combine(
                        as_of_date, datetime.max.time().replace(microsecond=0), tzinfo=UTC
                    )
                    latest_dt = datetime.combine(
                        latest_day, datetime.max.time().replace(microsecond=0), tzinfo=UTC
                    )
                    hours = max(0.0, (observed_dt - latest_dt).total_seconds() / 3600.0)
                    points.append(
                        WindowObservationPoint(
                            bucket_date=None,
                            field_name=None,
                            metric="freshness_h",
                            value=round(hours, 2),
                            origin="window_query",
                        )
                    )

            selects = ["COUNT(*)"]
            for col in sampled_cols:
                qc = _quote(col.name)
                selects.append(f"SUM({qc} IS NULL)")
                selects.append(f"COUNT(DISTINCT {qc})")
                if col.is_measure:
                    selects.append(f"SUM({qc})")

            rows = conn.execute(
                f"SELECT {bucket_expr} AS bucket, {', '.join(selects)} "
                f"FROM {q_table} WHERE {where_sql} GROUP BY bucket ORDER BY bucket",
                where_params,
            ).fetchall()

            seen: dict[str, tuple[Any, ...]] = {}
            for row in rows:
                day_parsed = _parse_day(row[0])
                if day_parsed is not None:
                    seen[day_parsed.isoformat()] = row

            measures = [c for c in sampled_cols if c.is_measure and request.include_quantiles]
            quantiles_by_field = (
                {
                    col.name: _sqlite_quantiles(
                        conn, q_table, bucket_expr, _quote(col.name), where_sql, where_params
                    )
                    for col in measures
                }
                if rows
                else {}
            )

            min_k = max(1, request.min_cohort_size)
            for b_str in window_bucket_days(first_date, last_date, axis.encoding):
                row = seen.get(b_str)
                count = int(row[1]) if row is not None else 0
                points.append(
                    WindowObservationPoint(
                        bucket_date=b_str,
                        field_name=None,
                        metric="rows",
                        value=float(count),
                        origin="window_query",
                    )
                )
                if row is None or count <= 0:
                    continue
                small_cohort = count < min_k
                pos = 2
                for col in sampled_cols:
                    nulls = int(row[pos] or 0)
                    distinct = int(row[pos + 1] or 0)
                    pos += 2
                    points.append(
                        WindowObservationPoint(
                            bucket_date=b_str,
                            field_name=col.name,
                            metric="null_rate",
                            value=round(nulls / count, 6),
                            origin="window_query",
                        )
                    )
                    points.append(
                        WindowObservationPoint(
                            bucket_date=b_str,
                            field_name=col.name,
                            metric="distinct",
                            value=float(distinct),
                            origin="window_query",
                        )
                    )
                    if col.is_measure:
                        raw_sum = row[pos]
                        pos += 1
                        if small_cohort:
                            points.append(
                                WindowObservationPoint(
                                    bucket_date=b_str,
                                    field_name=col.name,
                                    metric="sum",
                                    value=None,
                                    origin="window_query",
                                    suppressed_reason="small_cohort",
                                )
                            )
                        else:
                            points.append(
                                WindowObservationPoint(
                                    bucket_date=b_str,
                                    field_name=col.name,
                                    metric="sum",
                                    value=_to_float(raw_sum),
                                    origin="window_query",
                                )
                            )
                            if request.include_quantiles:
                                qvals = quantiles_by_field.get(col.name, {}).get(b_str, ())
                                for (m_name, _), qval in zip(_QUANTILES, qvals, strict=False):
                                    points.append(
                                        WindowObservationPoint(
                                            bucket_date=b_str,
                                            field_name=col.name,
                                            metric=m_name,
                                            value=qval,
                                            origin="window_query",
                                        )
                                    )

            if request.allow_small_domains and rows:
                for col in sampled_cols:
                    if col.is_text and not col.is_pii and not col.is_primary_key:
                        points.extend(
                            _sqlite_categories(
                                conn,
                                q_table,
                                bucket_expr,
                                col,
                                where_sql,
                                where_params,
                                min_cohort_size=min_k,
                            )
                        )
    except ConnectorFailure:
        raise
    except sqlite3.Error as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQLite observe_window failed for {request.object_name} ({type(exc).__name__}).",
        ) from exc

    return ObserveWindowResult(
        connector=connector_name,
        catalog=request.database or path.stem,
        namespace=request.namespace,
        object_name=request.object_name,
        points=tuple(points),
        origin="window_query",
        is_estimate=False,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        columns_sampled=len(sampled_cols),
        columns_total=len(eligible_cols),
    )


def _sqlite_bucket_expr(q_col: str, encoding: str) -> str:
    if encoding == "yyyy_mm_text":
        return f"substr(CAST({q_col} AS TEXT), 1, 7) || '-01'"
    if encoding == "yyyymm_int":
        return (
            f"substr(CAST({q_col} AS TEXT), 1, 4) || '-' || "
            f"substr(CAST({q_col} AS TEXT), 5, 2) || '-01'"
        )
    if encoding == "yyyymmdd_int":
        return (
            f"substr(CAST({q_col} AS TEXT), 1, 4) || '-' || "
            f"substr(CAST({q_col} AS TEXT), 5, 2) || '-' || "
            f"substr(CAST({q_col} AS TEXT), 7, 2)"
        )
    if encoding == "epoch_s":
        return f"date({q_col}, 'unixepoch')"
    if encoding == "epoch_ms":
        return f"date({q_col} / 1000, 'unixepoch')"
    # native_date or iso8601_text
    return f"substr(CAST({q_col} AS TEXT), 1, 10)"


def _sqlite_range_predicate(
    q_col: str,
    encoding: str,
    first: date,
    last: date,
) -> tuple[str, tuple[object, object]]:
    """Return a sargable native range predicate (never wrapping q_col in a function)."""
    if encoding == "yyyy_mm_text":
        # Half-open on months: whole start month through the month of ``last``.
        return f"{q_col} >= ? AND {q_col} < ?", (_as_yyyy_mm(first), _as_yyyy_mm(next_month(last)))
    if encoding == "yyyymm_int":
        return f"{q_col} >= ? AND {q_col} <= ?", (_as_yyyymm(first), _as_yyyymm(last))
    if encoding == "yyyymmdd_int":
        return f"{q_col} >= ? AND {q_col} <= ?", (_as_yyyymmdd(first), _as_yyyymmdd(last))
    if encoding == "epoch_s":
        lo = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())
        nxt = last + timedelta(days=1)
        hi = int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp())
        return f"{q_col} >= ? AND {q_col} < ?", (lo, hi)
    if encoding == "epoch_ms":
        lo = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp() * 1000)
        nxt = last + timedelta(days=1)
        hi = int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp() * 1000)
        return f"{q_col} >= ? AND {q_col} < ?", (lo, hi)
    # native_date or iso8601_text: lexicographic half-open interval is index-friendly
    nxt_iso = (last + timedelta(days=1)).isoformat()
    return f"{q_col} >= ? AND {q_col} < ?", (first.isoformat(), nxt_iso)


def _sqlite_upto_predicate(
    q_col: str,
    encoding: str,
    last: date,
) -> tuple[str, object]:
    if encoding == "yyyy_mm_text":
        return f"{q_col} < ?", _as_yyyy_mm(next_month(last))
    if encoding == "yyyymm_int":
        return f"{q_col} <= ?", _as_yyyymm(last)
    if encoding == "yyyymmdd_int":
        return f"{q_col} <= ?", _as_yyyymmdd(last)
    if encoding == "epoch_s":
        nxt = last + timedelta(days=1)
        return f"{q_col} < ?", int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp())
    if encoding == "epoch_ms":
        nxt = last + timedelta(days=1)
        return (
            f"{q_col} < ?",
            int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp() * 1000),
        )
    return f"{q_col} < ?", (last + timedelta(days=1)).isoformat()


def _sqlite_quantiles(
    conn: sqlite3.Connection,
    q_table: str,
    bucket_expr: str,
    q_col: str,
    where_sql: str,
    where_params: tuple[object, object],
) -> dict[str, list[float | None]]:
    """Compute p10/p50/p90 per day inside SQLite using window functions (zero raw rows)."""
    sql = (
        f"WITH ordered AS ("
        f"  SELECT {bucket_expr} AS bucket, CAST({q_col} AS REAL) AS v, "
        f"    ROW_NUMBER() OVER (PARTITION BY {bucket_expr} ORDER BY CAST({q_col} AS REAL)) AS rn, "
        f"    COUNT(*) OVER (PARTITION BY {bucket_expr}) AS cnt "
        f"  FROM {q_table} WHERE {where_sql} AND {q_col} IS NOT NULL"
        f") "
        f"SELECT bucket, "
        f"  MAX(CASE WHEN rn = MAX(1, CAST((cnt - 1) * 0.1 + 1 AS INT)) THEN v END), "
        f"  MAX(CASE WHEN rn = MAX(1, CAST((cnt - 1) * 0.5 + 1 AS INT)) THEN v END), "
        f"  MAX(CASE WHEN rn = MAX(1, CAST((cnt - 1) * 0.9 + 1 AS INT)) THEN v END) "
        f"FROM ordered GROUP BY bucket"
    )
    out: dict[str, list[float | None]] = {}
    for row in conn.execute(sql, where_params).fetchall():
        parsed = _parse_day(row[0])
        if parsed is not None:
            out[parsed.isoformat()] = [_to_float(row[1]), _to_float(row[2]), _to_float(row[3])]
    return out


def _sqlite_categories(
    conn: sqlite3.Connection,
    q_table: str,
    bucket_expr: str,
    col: ObserveColumnSpec,
    where_sql: str,
    where_params: tuple[object, object],
    *,
    min_cohort_size: int,
) -> list[WindowObservationPoint]:
    q_col = _quote(col.name)
    distinct = int(
        conn.execute(
            f"SELECT COUNT(DISTINCT {q_col}) FROM {q_table} WHERE {where_sql}",
            where_params,
        ).fetchone()[0]
        or 0
    )
    if distinct == 0 or distinct > _MAX_SMALL_DOMAIN:
        return []
    rows = conn.execute(
        f"SELECT {bucket_expr} AS bucket, CAST({q_col} AS TEXT), COUNT(*) "
        f"FROM {q_table} WHERE {where_sql} AND {q_col} IS NOT NULL "
        f"GROUP BY bucket, CAST({q_col} AS TEXT)",
        where_params,
    ).fetchall()
    by_bucket: dict[str, list[tuple[str, int]]] = {}
    for b_raw, val, cnt in rows:
        parsed = _parse_day(b_raw)
        if parsed is not None:
            by_bucket.setdefault(parsed.isoformat(), []).append((str(val), int(cnt)))
    k_cat = max(5, min_cohort_size // 2)
    points: list[WindowObservationPoint] = []
    for b_str, pairs in sorted(by_bucket.items()):
        total = sum(cnt for _, cnt in pairs)
        if total < min_cohort_size:
            points.append(
                WindowObservationPoint(
                    bucket_date=b_str,
                    field_name=col.name,
                    metric="category_dist",
                    value=None,
                    distribution=None,
                    origin="window_query",
                    suppressed_reason="small_cohort",
                )
            )
            continue
        pairs.sort(key=lambda item: (-item[1], item[0]))
        dist: dict[str, float] = {}
        other = 0
        for idx, (label, cnt) in enumerate(pairs):
            if idx < _TOP_K and cnt >= k_cat:
                dist[label] = round(cnt / total, 4)
            else:
                other += cnt
        if other > 0:
            dist["_other"] = round(other / total, 4)
        points.append(
            WindowObservationPoint(
                bucket_date=b_str,
                field_name=col.name,
                metric="category_dist",
                value=None,
                distribution=dist,
                origin="window_query",
            )
        )
    return points


def sqlite_observe_check(
    connector_name: str,
    path: Path,
    request: ObserveCheckRequest,
) -> ObserveCheckResult:
    """Stage 3 typed aggregate conservation/orphan check on SQLite (0 raw keys/rows)."""
    started = time.perf_counter()
    q_table = _quote(request.object_name)
    where_sql = "1 = 1"
    where_params: tuple[object, ...] = ()
    day_expr: str | None = None
    if request.time_axis is not None:
        q_date = _quote(request.time_axis.field)
        first = date.fromisoformat(request.time_axis.start_date)
        last = date.fromisoformat(request.time_axis.end_date)
        where_sql, where_params = _sqlite_range_predicate(
            q_date, request.time_axis.encoding, first, last
        )
        day_expr = _sqlite_bucket_expr(q_date, request.time_axis.encoding)

    buckets: list[CheckBucketValue] = []
    try:
        with closing(_connect_ro(path)) as conn:
            if request.check_kind == "measure_sum":
                if not request.measure_field:
                    raise ConnectorFailure("invalid_request", "measure_sum requires measure_field.")
                q_m = _quote(request.measure_field)
                if request.grain == "total" or day_expr is None:
                    row = conn.execute(
                        f"SELECT COUNT(*), SUM(CAST({q_m} AS REAL)) "
                        f"FROM {q_table} WHERE {where_sql}",
                        where_params,
                    ).fetchone()
                    buckets.append(
                        CheckBucketValue(
                            bucket="total",
                            row_count=int(row[0] or 0),
                            sum_value=_to_float(row[1]),
                        )
                    )
                else:
                    grp = f"substr({day_expr}, 1, 7)" if request.grain == "month" else day_expr
                    rows = conn.execute(
                        f"SELECT {grp} AS b, COUNT(*), SUM(CAST({q_m} AS REAL)) "
                        f"FROM {q_table} WHERE {where_sql} GROUP BY b ORDER BY b",
                        where_params,
                    ).fetchall()
                    for b_val, cnt, total in rows:
                        if b_val is not None:
                            buckets.append(
                                CheckBucketValue(
                                    bucket=str(b_val),
                                    row_count=int(cnt or 0),
                                    sum_value=_to_float(total),
                                )
                            )
            else:  # key_orphan_rate
                if not (request.key_field and request.dim_object and request.dim_key_field):
                    raise ConnectorFailure(
                        "invalid_request",
                        "key_orphan_rate requires key_field, dim_object, and dim_key_field.",
                    )
                q_fk = _quote(request.key_field)
                q_dim = _quote(request.dim_object)
                q_dk = _quote(request.dim_key_field)
                qualified_where = where_sql
                if request.time_axis is not None:
                    q_date = _quote(request.time_axis.field)
                    qualified_where = where_sql.replace(q_date, f"f.{q_date}")
                row = conn.execute(
                    f"SELECT COUNT(*), "
                    f"SUM(CASE WHEN f.{q_fk} IS NOT NULL AND d.{q_dk} IS NULL THEN 1 ELSE 0 END) "
                    f"FROM {q_table} AS f "
                    f"LEFT JOIN {q_dim} AS d ON f.{q_fk} = d.{q_dk} "
                    f"WHERE {qualified_where}",
                    where_params,
                ).fetchone()
                total_rows = int(row[0] or 0)
                orphans = int(row[1] or 0)
                rate = round(orphans / total_rows, 6) if total_rows > 0 else 0.0
                buckets.append(
                    CheckBucketValue(
                        bucket="total",
                        row_count=total_rows,
                        orphan_rows=orphans,
                        orphan_rate=rate,
                    )
                )
    except ConnectorFailure:
        raise
    except sqlite3.Error as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQLite observe_check failed for {request.object_name} ({type(exc).__name__}).",
        ) from exc

    return ObserveCheckResult(
        connector=connector_name,
        catalog=request.database or path.stem,
        check_kind=request.check_kind,
        namespace=request.namespace,
        object_name=request.object_name,
        buckets=tuple(buckets),
        origin="conservation_query",
        is_estimate=False,
        duration_ms=(time.perf_counter() - started) * 1000.0,
    )


def _load_sqlite_stat1(conn: sqlite3.Connection) -> dict[str, int]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'sqlite_stat1'"
    ).fetchone()
    if exists is None:
        return {}
    stats: dict[str, int] = {}
    for tbl, stat in conn.execute("SELECT tbl, stat FROM sqlite_stat1").fetchall():
        if not isinstance(tbl, str) or not isinstance(stat, str):
            continue
        first = stat.split(" ", 1)[0]
        if first.isdigit():
            stats.setdefault(tbl, int(first))
    return stats


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _as_yyyymmdd(value: date) -> int:
    return value.year * 10_000 + value.month * 100 + value.day


def _as_yyyymm(value: date) -> int:
    return value.year * 100 + value.month


def _as_yyyy_mm(value: date) -> str:
    return f"{value.year:04d}-{value.month:02d}"




def _parse_day(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _quote(identifier: str) -> str:
    return f'"{identifier.replace(chr(34), chr(34) * 2)}"'
