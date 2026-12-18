"""Read-only Stage 1 & Stage 2 observation routines for the SQL Server connector."""

from __future__ import annotations

import time
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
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
_TSQL_INCOMPARABLE = frozenset({"XML", "GEOGRAPHY", "GEOMETRY", "TEXT", "NTEXT", "IMAGE"})

_STAGE1_DMV_SQL = """
SELECT
    s.name AS namespace_name,
    o.name AS object_name,
    CASE o.type WHEN 'U' THEN 'table' ELSE 'view' END AS object_kind,
    CASE WHEN o.type = 'U' THEN ps.row_count ELSE NULL END AS row_count,
    sp.modification_counter AS mod_counter,
    sp.last_updated AS stats_updated_at,
    iu.last_user_update AS last_user_update
FROM sys.objects AS o
JOIN sys.schemas AS s ON s.schema_id = o.schema_id
LEFT JOIN (
    SELECT object_id, SUM(row_count) AS row_count
    FROM sys.dm_db_partition_stats
    WHERE index_id IN (0, 1)
    GROUP BY object_id
) AS ps ON ps.object_id = o.object_id
LEFT JOIN (
    SELECT st.object_id,
           MAX(p.modification_counter) AS modification_counter,
           MAX(p.last_updated) AS last_updated
    FROM sys.stats AS st
    CROSS APPLY sys.dm_db_stats_properties(st.object_id, st.stats_id) AS p
    GROUP BY st.object_id
) AS sp ON sp.object_id = o.object_id
LEFT JOIN (
    SELECT object_id, MAX(last_user_update) AS last_user_update
    FROM sys.dm_db_index_usage_stats
    WHERE database_id = DB_ID()
    GROUP BY object_id
) AS iu ON iu.object_id = o.object_id
WHERE o.type IN ('U', 'V')
  AND o.is_ms_shipped = 0
"""


def parse_sqlserver_metadata_rows(
    rows: list[dict[str, Any]],
    request: ObserveMetadataRequest,
) -> tuple[ObjectMetadataSnapshot, ...]:
    """Pure parser turning DMV rows into Stage 1 snapshots (views never auto-counted)."""
    by_key = {(str(r["namespace_name"]), str(r["object_name"])): r for r in rows}
    snapshots: list[ObjectMetadataSnapshot] = []
    for ref in request.objects:
        row = by_key.get((ref.namespace, ref.object_name))
        if row is None:
            snapshots.append(
                ObjectMetadataSnapshot(
                    namespace=ref.namespace,
                    object_name=ref.object_name,
                    kind=ref.kind,
                    row_count=None,
                    byte_size=None,
                    version_token=None,
                    last_modified_at=None,
                    origin="catalog_stats",
                    is_estimate=True,
                    note="object_not_found",
                )
            )
            continue
        kind = str(row.get("object_kind") or ref.kind)
        if kind == "view":
            # Views have no partition stats; never auto-COUNT_BIG(*) them in Stage 1.
            snapshots.append(
                ObjectMetadataSnapshot(
                    namespace=ref.namespace,
                    object_name=ref.object_name,
                    kind="view",
                    row_count=None,
                    byte_size=None,
                    version_token=None,
                    last_modified_at=None,
                    origin="catalog_stats",
                    is_estimate=True,
                    note="virtual_view",
                )
            )
            continue
        rc = int(row["row_count"]) if row.get("row_count") is not None else 0
        mod = row.get("mod_counter")
        last_upd = _iso_ts(row.get("last_user_update") or row.get("stats_updated_at"))
        token = f"{rc}:{mod if mod is not None else 'na'}:{last_upd or 'na'}"
        snapshots.append(
            ObjectMetadataSnapshot(
                namespace=ref.namespace,
                object_name=ref.object_name,
                kind="table",
                row_count=rc,
                byte_size=None,
                version_token=token,
                last_modified_at=last_upd,
                origin="catalog_stats",
                is_estimate=True,
            )
        )
    return tuple(snapshots)


def build_tsql_range_predicate(
    q_col: str,
    encoding: str,
    first: date,
    last: date,
) -> tuple[str, tuple[object, object]]:
    """Build a sargable T-SQL predicate so clustered date indexes and keys prune cleanly."""
    if encoding == "yyyy_mm_text":
        lo_ym = f"{first.year:04d}-{first.month:02d}"
        nxt = next_month(last)
        return f"{q_col} >= %s AND {q_col} < %s", (lo_ym, f"{nxt.year:04d}-{nxt.month:02d}")
    if encoding == "yyyymm_int":
        lo_m = first.year * 100 + first.month
        hi_m = last.year * 100 + last.month
        return f"{q_col} >= %s AND {q_col} <= %s", (lo_m, hi_m)
    if encoding == "yyyymmdd_int":
        lo = first.year * 10_000 + first.month * 100 + first.day
        hi = last.year * 10_000 + last.month * 100 + last.day
        return f"{q_col} >= %s AND {q_col} <= %s", (lo, hi)
    if encoding == "epoch_s":
        lo = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())
        nxt = last + timedelta(days=1)
        hi = int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp())
        return f"{q_col} >= %s AND {q_col} < %s", (lo, hi)
    if encoding == "epoch_ms":
        lo = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp() * 1000)
        nxt = last + timedelta(days=1)
        hi = int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).timestamp() * 1000)
        return f"{q_col} >= %s AND {q_col} < %s", (lo, hi)
    nxt_iso = (last + timedelta(days=1)).isoformat()
    return f"{q_col} >= %s AND {q_col} < %s", (first.isoformat(), nxt_iso)


def build_tsql_bucket_expr(q_col: str, encoding: str) -> str:
    if encoding == "yyyy_mm_text":
        return f"LEFT(CAST({q_col} AS nvarchar(32)), 7) + '-01'"
    if encoding == "yyyymm_int":
        return (
            f"CONVERT(char(10), DATEFROMPARTS(CAST({q_col} AS int) / 100, "
            f"CAST({q_col} AS int) % 100, 1), 23)"
        )
    if encoding == "yyyymmdd_int":
        return f"CONVERT(char(10), TRY_CONVERT(date, CAST({q_col} AS char(8)), 112), 23)"
    if encoding == "epoch_s":
        return f"CONVERT(char(10), DATEADD(second, {q_col}, '1970-01-01'), 23)"
    if encoding == "epoch_ms":
        return f"CONVERT(char(10), DATEADD(second, {q_col} / 1000, '1970-01-01'), 23)"
    if encoding == "iso8601_text":
        return f"LEFT(CAST({q_col} AS nvarchar(32)), 10)"
    return f"CONVERT(char(10), CAST({q_col} AS date), 23)"


def sqlserver_observe_metadata(
    connector_name: str,
    connection: Any,
    database: str,
    request: ObserveMetadataRequest,
) -> ObserveMetadataResult:
    """Execute Stage 1 batch DMV query on SQL Server (read-only, rollback-only)."""
    started = time.perf_counter()
    cursor: Any | None = None
    try:
        cursor = connection.cursor(as_dict=True)
        cursor.execute(_STAGE1_DMV_SQL)
        rows = list(cursor.fetchall())
    except Exception as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQL Server observe_metadata failed ({type(exc).__name__}).",
        ) from exc
    finally:
        if cursor is not None:
            with suppress(Exception):
                cursor.close()
        with suppress(Exception):
            connection.rollback()

    snapshots = parse_sqlserver_metadata_rows(rows, request)
    return ObserveMetadataResult(
        connector=connector_name,
        catalog=database,
        snapshots=snapshots,
        duration_ms=(time.perf_counter() - started) * 1000.0,
    )


def sqlserver_observe_window(
    connector_name: str,
    connection: Any,
    database: str,
    request: ObserveWindowRequest,
) -> ObserveWindowResult:
    """Execute Stage 2 bounded sargable window sketch on SQL Server (read-only)."""
    started = time.perf_counter()
    if request.time_axis is None:
        return ObserveWindowResult(
            connector=connector_name,
            catalog=database,
            namespace=request.namespace,
            object_name=request.object_name,
            points=(),
            origin="window_query",
            duration_ms=(time.perf_counter() - started) * 1000.0,
            columns_sampled=0,
            columns_total=len(request.columns),
            note="no_time_axis",
        )

    axis = request.time_axis
    as_of_date = date.fromisoformat(request.as_of)
    last = date.fromisoformat(axis.end_date)
    first = window_start(date.fromisoformat(axis.start_date), last, axis.encoding)

    eligible = [
        c
        for c in request.columns
        if c.name != axis.field and _base_type(c.data_type) not in _TSQL_INCOMPARABLE
    ]
    sampled = eligible[: max(1, request.max_columns)] if eligible else []
    q_ref = f"{_bracket(request.namespace)}.{_bracket(request.object_name)}"
    q_date = _bracket(axis.field)
    bucket_expr = build_tsql_bucket_expr(q_date, axis.encoding)
    where_sql, where_params = build_tsql_range_predicate(q_date, axis.encoding, first, last)

    cursor: Any | None = None
    points: list[WindowObservationPoint] = []
    try:
        cursor = connection.cursor()
        selects = ["COUNT_BIG(*)"]
        for col in sampled:
            qc = _bracket(col.name)
            selects.append(f"SUM(CASE WHEN {qc} IS NULL THEN 1 ELSE 0 END)")
            selects.append(f"COUNT(DISTINCT {qc})")
            if col.is_measure:
                selects.append(f"SUM(CAST({qc} AS float))")

        cursor.execute(
            f"SELECT {bucket_expr} AS bucket, {', '.join(selects)} "
            f"FROM {q_ref} WHERE {where_sql} GROUP BY {bucket_expr} ORDER BY bucket",
            where_params,
        )
        rows = list(cursor.fetchall())
        seen = {str(r[0])[:10]: r for r in rows if r[0] is not None}

        if seen:
            latest_day = bucket_period_end(date.fromisoformat(max(seen)), axis.encoding, as_of_date)
            obs_dt = datetime.combine(
                as_of_date, datetime.max.time().replace(microsecond=0), tzinfo=UTC
            )
            lat_dt = datetime.combine(
                latest_day, datetime.max.time().replace(microsecond=0), tzinfo=UTC
            )
            hours = max(0.0, (obs_dt - lat_dt).total_seconds() / 3600.0)
            points.append(
                WindowObservationPoint(
                    bucket_date=None,
                    field_name=None,
                    metric="freshness_h",
                    value=round(hours, 2),
                    origin="window_query",
                )
            )

        quantiles_by_field: dict[str, dict[str, list[float | None]]] = {}
        if rows and request.include_quantiles:
            for col in sampled:
                if col.is_measure:
                    quantiles_by_field[col.name] = _tsql_quantiles(
                        cursor, q_ref, bucket_expr, _bracket(col.name), where_sql, where_params
                    )

        min_k = max(1, request.min_cohort_size)
        for b_str in window_bucket_days(first, last, axis.encoding):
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
            for col in sampled:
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
                                value=float(raw_sum) if raw_sum is not None else None,
                                origin="window_query",
                            )
                        )
                        if request.include_quantiles:
                            qvals = quantiles_by_field.get(col.name, {}).get(b_str, ())
                            for m_name, qval in zip(("p10", "p50", "p90"), qvals, strict=False):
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
            for col in sampled:
                if col.is_text and not col.is_pii and not col.is_primary_key:
                    points.extend(
                        _tsql_categories(
                            cursor,
                            q_ref,
                            bucket_expr,
                            col,
                            where_sql,
                            where_params,
                            min_cohort_size=min_k,
                        )
                    )
    except ConnectorFailure:
        raise
    except Exception as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQL Server observe_window failed for {request.namespace}.{request.object_name} "
            f"({type(exc).__name__}).",
        ) from exc
    finally:
        if cursor is not None:
            with suppress(Exception):
                cursor.close()
        with suppress(Exception):
            connection.rollback()

    return ObserveWindowResult(
        connector=connector_name,
        catalog=database,
        namespace=request.namespace,
        object_name=request.object_name,
        points=tuple(points),
        origin="window_query",
        is_estimate=False,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        columns_sampled=len(sampled),
        columns_total=len(eligible),
    )


def _tsql_quantiles(
    cursor: Any,
    q_ref: str,
    bucket_expr: str,
    q_col: str,
    where_sql: str,
    where_params: tuple[object, object],
) -> dict[str, list[float | None]]:
    cursor.execute(
        f"SELECT DISTINCT {bucket_expr} AS bucket, "
        f"PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY CAST({q_col} AS float)) "
        f"OVER (PARTITION BY {bucket_expr}), "
        f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY CAST({q_col} AS float)) "
        f"OVER (PARTITION BY {bucket_expr}), "
        f"PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY CAST({q_col} AS float)) "
        f"OVER (PARTITION BY {bucket_expr}) "
        f"FROM {q_ref} WHERE {where_sql} AND {q_col} IS NOT NULL",
        where_params,
    )
    out: dict[str, list[float | None]] = {}
    for row in cursor.fetchall():
        if row[0] is not None:
            out[str(row[0])[:10]] = [
                float(v) if v is not None else None for v in (row[1], row[2], row[3])
            ]
    return out


def _tsql_categories(
    cursor: Any,
    q_ref: str,
    bucket_expr: str,
    col: ObserveColumnSpec,
    where_sql: str,
    where_params: tuple[object, object],
    *,
    min_cohort_size: int,
) -> list[WindowObservationPoint]:
    q_col = _bracket(col.name)
    cursor.execute(
        f"SELECT COUNT(DISTINCT {q_col}) FROM {q_ref} WHERE {where_sql}",
        where_params,
    )
    distinct = int(cursor.fetchone()[0] or 0)
    if distinct == 0 or distinct > _MAX_SMALL_DOMAIN:
        return []
    cursor.execute(
        f"SELECT {bucket_expr} AS bucket, CAST({q_col} AS nvarchar(4000)), COUNT_BIG(*) "
        f"FROM {q_ref} WHERE {where_sql} AND {q_col} IS NOT NULL "
        f"GROUP BY {bucket_expr}, CAST({q_col} AS nvarchar(4000))",
        where_params,
    )
    by_bucket: dict[str, list[tuple[str, int]]] = {}
    for b_raw, val, cnt in cursor.fetchall():
        if b_raw is not None:
            by_bucket.setdefault(str(b_raw)[:10], []).append((str(val), int(cnt)))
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


def sqlserver_observe_check(
    connector_name: str,
    connection: Any,
    database: str,
    request: ObserveCheckRequest,
) -> ObserveCheckResult:
    """Stage 3 typed aggregate conservation/orphan check on SQL Server (rollback-only)."""
    started = time.perf_counter()
    q_ref = f"{_bracket(request.namespace)}.{_bracket(request.object_name)}"
    where_sql = "1 = 1"
    where_params: tuple[object, ...] = ()
    day_expr: str | None = None
    if request.time_axis is not None:
        q_date = _bracket(request.time_axis.field)
        first = date.fromisoformat(request.time_axis.start_date)
        last = date.fromisoformat(request.time_axis.end_date)
        where_sql, where_params = build_tsql_range_predicate(
            q_date, request.time_axis.encoding, first, last
        )
        day_expr = build_tsql_bucket_expr(q_date, request.time_axis.encoding)

    cursor: Any | None = None
    buckets: list[CheckBucketValue] = []
    try:
        cursor = connection.cursor()
        if request.check_kind == "measure_sum":
            if not request.measure_field:
                raise ConnectorFailure("invalid_request", "measure_sum requires measure_field.")
            q_m = _bracket(request.measure_field)
            if request.grain == "total" or day_expr is None:
                cursor.execute(
                    f"SELECT COUNT_BIG(*), SUM(CAST({q_m} AS float)) "
                    f"FROM {q_ref} WHERE {where_sql}",
                    where_params or None,
                )
                row = cursor.fetchone()
                buckets.append(
                    CheckBucketValue(
                        bucket="total",
                        row_count=int(row[0] or 0),
                        sum_value=float(row[1]) if row[1] is not None else None,
                    )
                )
            else:
                grp = f"LEFT({day_expr}, 7)" if request.grain == "month" else day_expr
                cursor.execute(
                    f"SELECT {grp} AS b, COUNT_BIG(*), SUM(CAST({q_m} AS float)) "
                    f"FROM {q_ref} WHERE {where_sql} GROUP BY {grp} ORDER BY b",
                    where_params or None,
                )
                for b_val, cnt, total in cursor.fetchall():
                    if b_val is not None:
                        buckets.append(
                            CheckBucketValue(
                                bucket=str(b_val),
                                row_count=int(cnt or 0),
                                sum_value=float(total) if total is not None else None,
                            )
                        )
        else:
            if not (request.key_field and request.dim_object and request.dim_key_field):
                raise ConnectorFailure(
                    "invalid_request",
                    "key_orphan_rate requires key_field, dim_object, and dim_key_field.",
                )
            dim_ns = request.dim_namespace or request.namespace
            q_dim = f"{_bracket(dim_ns)}.{_bracket(request.dim_object)}"
            q_fk = _bracket(request.key_field)
            q_dk = _bracket(request.dim_key_field)
            q_where = where_sql
            if request.time_axis is not None:
                q_date = _bracket(request.time_axis.field)
                q_where = where_sql.replace(q_date, f"f.{q_date}")
            cursor.execute(
                f"SELECT COUNT_BIG(*), "
                f"SUM(CASE WHEN f.{q_fk} IS NOT NULL AND d.{q_dk} IS NULL THEN 1 ELSE 0 END) "
                f"FROM {q_ref} AS f "
                f"LEFT JOIN {q_dim} AS d ON f.{q_fk} = d.{q_dk} "
                f"WHERE {q_where}",
                where_params or None,
            )
            row = cursor.fetchone()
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
    except Exception as exc:
        raise ConnectorFailure(
            "observe_failed",
            f"SQL Server observe_check failed for {request.namespace}.{request.object_name} "
            f"({type(exc).__name__}).",
        ) from exc
    finally:
        if cursor is not None:
            with suppress(Exception):
                cursor.close()
        with suppress(Exception):
            connection.rollback()

    return ObserveCheckResult(
        connector=connector_name,
        catalog=database,
        check_kind=request.check_kind,
        namespace=request.namespace,
        object_name=request.object_name,
        buckets=tuple(buckets),
        origin="conservation_query",
        is_estimate=False,
        duration_ms=(time.perf_counter() - started) * 1000.0,
    )


def _bracket(identifier: str) -> str:
    if not identifier or not identifier.isprintable():
        raise ConnectorFailure(
            "unsafe_identifier", f"Unsupported SQL Server identifier: {identifier!r}"
        )
    return "[" + identifier.replace("]", "]]") + "]"


def _base_type(data_type: str) -> str:
    return data_type.upper().split("(", 1)[0].strip()


def _iso_ts(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)
