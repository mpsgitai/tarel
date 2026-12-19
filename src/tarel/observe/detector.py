"""Pure-stdlib 4-axis detection over stored aggregate sketches (zero ML dependencies)."""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from tarel.connectors.observe_contracts import (
    MONTH_ENCODINGS,
    bucket_period_end,
    month_end,
    next_month,
)
from tarel.observe.contracts import (
    CADENCE_MAX_HOURS,
    CoverageEntry,
    CoverageLedger,
    Finding,
    PulseEntry,
    Signal,
    StoredObservation,
)

SCORE_ALERT = 3.5
SCORE_NOTABLE = 2.0
BASELINE_DAYS = 28
BASELINE_MONTHS_DAYS = 366  # month grains: up to 12 closed months of history
MIN_WEEKDAY_POINTS = 4
MIN_BASELINE_POINTS = 5
NOISY_SPREAD = 0.3
VOLUME_MIN_RELATIVE = 0.10
MEDIAN_MIN_RELATIVE = 0.05
NULL_MIN_DELTA = 0.05
TVD_ALERT = 0.15
RATIO_MIN_DELTA = 0.02
GRAIN_RATIO = (0.5, 2.0)
RETRO_MIN_RELATIVE = 0.001
HIGH_STRENGTH = 2.0
CERTAIN = 99.0

Key = tuple[str, str | None, str, str | None]  # object_id, field, metric, upstream


@dataclass(frozen=True, slots=True)
class Baseline:
    median: float
    scale: float
    spread: float
    points: int

    def score(self, value: float) -> float:
        return min(abs(value - self.median) / self.scale, CERTAIN)

    def band(self) -> tuple[float, float]:
        width = SCORE_ALERT * self.scale
        return (round(self.median - width, 4), round(self.median + width, 4))

    @property
    def noisy(self) -> bool:
        return self.median != 0 and self.spread / abs(self.median) > NOISY_SPREAD


class ObservationSeries:
    """In-memory index of stored observations per bucket and per run."""

    def __init__(self, records: Iterable[tuple[str, str, StoredObservation]]) -> None:
        self.values: dict[Key, dict[str, float]] = {}
        self.dists: dict[Key, dict[str, dict[str, float]]] = {}
        self.history: dict[Key, dict[str, list[tuple[str, float]]]] = {}
        self.snapshots: dict[str, list[float]] = {}
        self.snapshot_origin: dict[str, tuple[str, bool]] = {}
        self.freshness_h: dict[str, float] = {}
        self.freshness_as_of: dict[str, str] = {}
        self.latest_scalars: dict[tuple[str, str | None, str], tuple[float, str]] = {}
        for _, run_id, item in records:
            key = (item.object_id, item.field_name, item.metric, item.upstream_object_id)
            if item.bucket_date is None:
                if item.metric == "rows" and item.value is not None:
                    self.snapshots.setdefault(item.object_id, []).append(item.value)
                    self.snapshot_origin[item.object_id] = (item.origin, item.is_estimate)
                elif item.metric == "freshness_h" and item.value is not None:
                    self.freshness_h[item.object_id] = item.value
                    if len(run_id) >= 12 and run_id.startswith("run_") and run_id[4:12].isdigit():
                        d = run_id[4:12]
                        self.freshness_as_of[item.object_id] = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                elif item.value is not None:
                    self.latest_scalars[(item.object_id, item.field_name, item.metric)] = (
                        item.value,
                        item.origin,
                    )
            elif item.distribution is not None:
                self.dists.setdefault(key, {})[item.bucket_date] = item.distribution
            elif item.value is not None:
                self.values.setdefault(key, {})[item.bucket_date] = item.value
                self.history.setdefault(key, {}).setdefault(item.bucket_date, []).append(
                    (run_id, item.value)
                )


def _effective_freshness_h(
    series: ObservationSeries, obj: str, day: date, encoding: str | None = None
) -> float | None:
    """Recompute staleness against `day` even when unchanged objects skipped Stage 2."""
    candidates: list[float] = []
    row_buckets = series.values.get((obj, None, "rows", None), {})
    nonzero_days = [b for b, v in row_buckets.items() if v > 0]
    stored = series.freshness_h.get(obj)
    if stored is not None:
        recorded_day = _parse_day(series.freshness_as_of.get(obj))
        if recorded_day is None:
            candidates.append(stored)
        elif encoding in MONTH_ENCODINGS:
            # The stored hours run from the latest month's period end, clamped to the recording
            # day; a month still running then stays fresh until it ends, not +24h per day.
            period_end = recorded_day - timedelta(days=int(stored // 24))
            if period_end >= recorded_day:
                period_end = month_end(recorded_day)
            candidates.append(max(0.0, float((day - min(period_end, day)).days * 24)))
        else:
            candidates.append(stored + max(0.0, float((day - recorded_day).days * 24)))
    if nonzero_days:
        try:
            latest_b = bucket_period_end(date.fromisoformat(max(nonzero_days)), encoding, day)
            candidates.append(max(0.0, float((day - latest_b).days * 24)))
        except ValueError:
            pass
    return max(candidates) if candidates else None


def _parse_day(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _run_day(run_id: str) -> date | None:
    """The as-of day encoded in a run id (`run_YYYYMMDD_...` or legacy `YYYYMMDDT...`)."""
    digits = run_id[4:12] if run_id.startswith("run_") else run_id[:8]
    if len(digits) != 8 or not digits.isdigit():
        return None
    return _parse_day(f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}")


def month_grained_objects(
    series: ObservationSeries, entries: Sequence[CoverageEntry]
) -> set[str]:
    """Objects with a month encoding whose row buckets really are month starts.

    The files connector observes whole-file snapshots under the observation day even for a
    month-annotated column, so those objects stay on the daily evaluation path.
    """
    result: set[str] = set()
    for entry in entries:
        if entry.time_encoding not in MONTH_ENCODINGS:
            continue
        buckets = series.values.get((entry.object_id, None, "rows", None), {})
        if buckets and all(b.endswith("-01") for b in buckets):
            result.add(entry.object_id)
    return result


def build_coverage_ledger(entries: Sequence[CoverageEntry]) -> CoverageLedger:
    observed = sum(1 for item in entries if item.status == "observed")
    degraded = sum(1 for item in entries if item.status == "degraded")
    blind = sum(1 for item in entries if item.status == "blind")
    by_depth: dict[str, int] = {}
    degraded_reasons: dict[str, int] = {}
    blind_reasons: dict[str, int] = {}
    for item in entries:
        if item.status == "observed":
            by_depth[item.depth] = by_depth.get(item.depth, 0) + 1
        if item.status == "degraded":
            key = item.reason or "degraded"
            degraded_reasons[key] = degraded_reasons.get(key, 0) + 1
        elif item.status == "blind":
            key = item.reason or "blind"
            blind_reasons[key] = blind_reasons.get(key, 0) + 1
    return CoverageLedger(
        total=len(entries),
        observed=observed,
        degraded=degraded,
        blind=blind,
        by_depth=by_depth,
        degraded_reasons=degraded_reasons,
        blind_reasons=blind_reasons,
    )


def evaluation_bucket(day: date, encoding: str | None) -> date:
    """The bucket judged on `day`: the day itself, or the last closed month for month grains.

    A running month is still filling up, so comparing it with complete months would report a
    volume drop every day until the month ends.
    """
    if encoding in MONTH_ENCODINGS:
        return (day.replace(day=1) - timedelta(days=1)).replace(day=1)
    return day


def baseline(
    points: dict[str, float], day: date, skip: set[str], *, monthly: bool = False
) -> Baseline | None:
    window = _window_buckets(points, day, skip, monthly=monthly)
    groups: dict[int, list[float]] = {}
    for b in window:
        groups.setdefault(date.fromisoformat(b).weekday(), []).append(points[b])
    same_weekday = [] if monthly else groups.get(day.weekday(), [])
    weekly = len(same_weekday) >= MIN_WEEKDAY_POINTS
    if not weekly and len(window) < MIN_BASELINE_POINTS:
        return None
    level = statistics.median(same_weekday if weekly else [points[b] for b in window])
    if not weekly:
        groups = {0: [points[b] for b in window]}
    centers = {k: statistics.median(v) for k, v in groups.items() if len(v) >= 2}
    if not centers:
        return Baseline(level, max(0.02 * abs(level), 1e-6), 0.0, len(window))
    if level != 0 and all(centers.values()):
        deviations = [
            abs(v - centers[k]) / abs(centers[k])
            for k, vs in groups.items()
            if k in centers
            for v in vs
        ]
        spread = 1.4826 * statistics.median(deviations) * abs(level)
    else:
        deviations = [abs(v - centers[k]) for k, vs in groups.items() if k in centers for v in vs]
        spread = 1.4826 * statistics.median(deviations)
    return Baseline(level, max(spread, 0.02 * abs(level), 1e-6), spread, len(window))


def tvd(p: dict[str, float], q: dict[str, float]) -> float:
    return 0.5 * sum(abs(p.get(k, 0.0) - q.get(k, 0.0)) for k in set(p) | set(q))


@dataclass(frozen=True, slots=True)
class EvaluationOutput:
    findings: tuple[Finding, ...]
    notable: tuple[Signal, ...]
    pulse: tuple[PulseEntry, ...]
    edge_shifts: tuple[dict[str, object], ...]
    noisy: tuple[str, ...]
    suppressed_findings: int = 0


def _signal_is_ignored(
    sig: Signal,
    bucket: str,
    ignored: set[tuple[str, str | None, str]],
    *,
    metric_name: str | None = None,
) -> bool:
    """Return True when an ignored window covers this signal on the active bucket."""
    if not ignored:
        return False
    buckets = {bucket}
    if sig.details:
        detail_bucket = sig.details.get("bucket_date")
        if isinstance(detail_bucket, str) and len(detail_bucket) == 10:
            buckets.add(detail_bucket)
    candidate_metrics: set[str | None] = {None, sig.category, sig.rule}
    if sig.category == "conservation":
        candidate_metrics.add("mass_ratio")
    if metric_name:
        candidate_metrics.add(metric_name)
    if sig.field:
        candidate_metrics.add(sig.field)
    return any(
        (sig.object_id, m, b) in ignored for b in buckets for m in candidate_metrics
    )


def evaluate_observations(
    series: ObservationSeries,
    *,
    day: date,
    latest_runs: set[str],
    coverage_entries: Sequence[CoverageEntry],
    primary_keys: Mapping[str, set[str]],
    cadences: Mapping[str, str | None],
    edges: Sequence[tuple[str, str]],
    ignored: set[tuple[str, str | None, str]],
    schema_change_reports: Mapping[str, str | None],
    extra_signals: Sequence[Signal] = (),
) -> EvaluationOutput:
    """Evaluate all 4 axes and fold signals into per-object findings & pulse entries."""
    by_obj = {entry.object_id: entry for entry in coverage_entries}
    as_of_bucket = day.isoformat()
    month_objs = month_grained_objects(series, coverage_entries)

    def grain(obj: str) -> str | None:
        """The encoding that decides bucket semantics: month only for month-start series."""
        encoding = by_obj[obj].time_encoding
        return encoding if obj in month_objs or encoding not in MONTH_ENCODINGS else None

    alerts: list[Signal] = []
    notable: list[Signal] = []
    noisy: set[str] = set()
    suppressed_count = 0

    for sig in extra_signals:
        if _signal_is_ignored(sig, as_of_bucket, ignored):
            suppressed_count += 1
            continue
        alerts.append(sig)

    def skip_for(obj: str, metric: str) -> set[str]:
        return {b for o, m, b in ignored if o == obj and m in (None, metric)}

    def add(
        sig: Signal,
        is_alert: bool,
        *,
        metric_name: str | None = None,
        eval_bucket: str | None = None,
    ) -> None:
        nonlocal suppressed_count
        if is_alert and (
            _signal_is_ignored(sig, as_of_bucket, ignored, metric_name=metric_name)
            or (
                eval_bucket is not None
                and eval_bucket != as_of_bucket
                and _signal_is_ignored(sig, eval_bucket, ignored, metric_name=metric_name)
            )
        ):
            suppressed_count += 1
            return
        if is_alert:
            alerts.append(sig)
        elif sig.score > SCORE_NOTABLE or sig.rule == "tvd_shift":
            notable.append(sig)

    preserving_edges = _preserving_edges(series, day, edges, ignored)

    # 1. Snapshot emptiness + cadence SLA + file-specific quality signals
    for entry in coverage_entries:
        obj = entry.object_id
        if entry.status == "blind":
            continue
        snaps = series.snapshots.get(obj, [])
        if snaps and snaps[-1] == 0 and any(v > 0 for v in snaps[:-1]):
            origin, is_est = series.snapshot_origin.get(
                obj, (entry.origin or "catalog_stats", False)
            )
            add(
                Signal(
                    obj,
                    "volume_shift",
                    "empty",
                    CERTAIN,
                    CERTAIN,
                    f"{entry.label} is empty{' (estimate)' if is_est else ''}; "
                    f"it had {int(max(snaps[:-1]))} rows in an earlier run.",
                    origin,
                    value=0.0,
                ),
                True,
                metric_name="rows",
            )
        cadence = cadences.get(obj)
        fresh = _effective_freshness_h(series, obj, day, grain(obj))
        if cadence and fresh is not None and cadence in CADENCE_MAX_HOURS:
            limit = CADENCE_MAX_HOURS[cadence]
            if fresh > limit:
                add(
                    Signal(
                        obj,
                        "volume_shift",
                        "stale_cadence",
                        round(fresh / limit, 2),
                        round(fresh / limit, 2),
                        f"{entry.label} is stale ({fresh:.1f}h old vs {cadence} "
                        f"cadence limit {limit:.0f}h).",
                        entry.origin or "window_query",
                        value=fresh,
                        expected_range=(0.0, limit),
                    ),
                    True,
                    metric_name="freshness_h",
                )
        # Spreadsheet / file-native quality metrics
        hdr = series.latest_scalars.get((obj, None, "header_drift"))
        if hdr is not None and hdr[0] >= 1.0:
            add(
                Signal(
                    obj,
                    "quality_shift",
                    "header_drift",
                    CERTAIN,
                    CERTAIN,
                    f"{entry.label}: column header fingerprint changed since last observation.",
                    hdr[1],
                    value=hdr[0],
                ),
                True,
            )
        err_rate = series.latest_scalars.get((obj, None, "error_cell_rate"))
        if err_rate is not None and err_rate[0] > 0.0:
            add(
                Signal(
                    obj,
                    "quality_shift",
                    "error_cell_rate",
                    round(err_rate[0] * 100.0, 2),
                    max(2.0, err_rate[0] * 50.0),
                    f"{entry.label}: spreadsheet formula error cell rate is "
                    f"{err_rate[0]:.1%} (#REF!/#N/A/#DIV/0!).",
                    err_rate[1],
                    value=err_rate[0],
                    expected_range=(0.0, 0.0),
                ),
                err_rate[0] >= 0.01,
            )

    # 2. Time-bucketed Liveness, Shape, and Flow signals
    for key, points in series.values.items():
        obj, field_name, metric, upstream = key
        if obj not in by_obj:
            continue
        encoding = grain(obj)
        monthly = encoding in MONTH_ENCODINGS
        eval_day = evaluation_bucket(day, encoding)
        bucket = eval_day.isoformat()
        label = by_obj[obj].label
        name = f"{label}.{field_name}" if field_name else label
        if metric == "rows" and field_name is None and (monthly or bucket in points):
            for retro in _retroactive_changes(series, key, day, latest_runs, name, encoding):
                add(retro, True, metric_name="rows", eval_bucket=bucket)
        if bucket not in points:
            continue
        if metric == "lineage_ratio" and (upstream, obj) not in preserving_edges:
            continue
        base = baseline(points, eval_day, skip_for(obj, metric), monthly=monthly)
        if base is None:
            continue
        value = points[bucket]
        score = base.score(value)
        delta = value - base.median
        unusual = score > SCORE_ALERT
        if metric in {"rows", "p50", "lineage_ratio"} and base.noisy:
            noisy.add(f"{name}:{metric}")
            unusual = False

        spec = _evaluate_scalar_rule(
            metric=metric,
            name=name,
            bucket=bucket,
            value=value,
            delta=delta,
            base=base,
            unusual=unusual,
            obj=obj,
            field_name=field_name,
            upstream=upstream,
            primary_keys=primary_keys,
            series=series,
            by_obj=by_obj,
        )
        if spec is not None:
            category, rule, summary, is_alarm, fixed_strength = spec
            origin = "derived" if metric == "lineage_ratio" else "window_query"
            add(
                Signal(
                    obj,
                    category,
                    rule,
                    score,
                    score / SCORE_ALERT if fixed_strength is None else fixed_strength,
                    summary,
                    origin,
                    field=field_name,
                    upstream_object_id=upstream,
                    value=value,
                    expected_range=base.band(),
                ),
                is_alarm,
                metric_name=metric,
                eval_bucket=bucket,
            )

    # 3. Categorical distribution shift (TVD)
    for (obj, field_name, _, _), dists in series.dists.items():
        if obj not in by_obj:
            continue
        monthly = grain(obj) in MONTH_ENCODINGS
        eval_day = evaluation_bucket(day, grain(obj))
        bucket = eval_day.isoformat()
        if bucket not in dists:
            continue
        skip = skip_for(obj, "category_dist")
        past = [dists[b] for b in _window_buckets(dists, eval_day, skip, monthly=monthly)]
        if len(past) < MIN_BASELINE_POINTS:
            continue
        keys = {k for d in past for k in d}
        reference = {k: round(statistics.fmean(d.get(k, 0.0) for d in past), 4) for k in keys}
        current = dists[bucket]
        distance = tvd(current, reference)
        if distance < TVD_ALERT / 2:
            continue
        driver = max(
            keys | set(current),
            key=lambda k: abs(current.get(k, 0.0) - reference.get(k, 0.0)),
        )
        name = f"{by_obj[obj].label}.{field_name}" if field_name else by_obj[obj].label
        summary = (
            f"{name}: distribution shifted by {distance * 100:.0f} pp (TVD={distance:.2f}); "
            f"top driver {driver!r} {reference.get(driver, 0.0):.0%} -> "
            f"{current.get(driver, 0.0):.0%}."
        )
        add(
            Signal(
                obj,
                "distribution_shift",
                "tvd_shift",
                distance,
                distance / TVD_ALERT,
                summary,
                "window_query",
                field=field_name,
                value=round(distance, 4),
                distribution_comparison={"baseline": reference, "current": current},
            ),
            distance >= TVD_ALERT,
            metric_name="category_dist",
            eval_bucket=bucket,
        )

    # 4. Fold per-object findings + upstream lineage folding + edge shifts
    findings, edge_shifts = _fold_findings(
        alerts=alerts,
        day=day,
        by_obj=by_obj,
        edges=edges,
        schema_change_reports=schema_change_reports,
    )
    anomalous_objs = {f.object_id for f in findings}

    # 5. Build Pulse entries for EVERY in-scope object (honest Coverage + Liveness)
    pulse_entries: list[PulseEntry] = []
    for entry in coverage_entries:
        obj = entry.object_id
        graph_schema_change = schema_change_reports.get(entry.graph)
        if entry.status == "blind":
            pulse_entries.append(
                PulseEntry(
                    graph=entry.graph,
                    object_id=obj,
                    label=entry.label,
                    state="blind",
                    coverage_status="blind",
                    coverage_reason=entry.reason,
                    depth=entry.depth,
                    origin=entry.origin or "none",
                    is_estimate=False,
                    rows=None,
                    delta_7d_pct=None,
                    schema_change_report=graph_schema_change,
                )
            )
            continue

        row_series = series.values.get((obj, None, "rows", None), {})
        spark = tuple(
            float(row_series[(day - timedelta(days=i)).isoformat()])
            for i in range(13, -1, -1)
            if (day - timedelta(days=i)).isoformat() in row_series
        )
        snaps = series.snapshots.get(obj, [])
        latest_rows: int | None = None
        if snaps:
            latest_rows = int(snaps[-1])
        elif spark:
            latest_rows = int(spark[-1])

        base_rows = baseline(row_series, day, skip_for(obj, "rows")) if row_series else None
        delta_7d = _delta_7d(row_series, day, snaps)
        if obj in anomalous_objs:
            state = "anomalous"
        elif latest_rows == 0:
            state = "empty"
        elif (delta_7d is not None and abs(delta_7d) > 0.0) or (
            spark and any(v > 0 for v in spark[-7:]) and not entry.stage2_skipped
        ):
            state = "active"
        else:
            state = "static"

        origin, is_est = series.snapshot_origin.get(
            obj, (entry.origin or "catalog_stats", entry.is_estimate)
        )
        pulse_entries.append(
            PulseEntry(
                graph=entry.graph,
                object_id=obj,
                label=entry.label,
                state=state,
                coverage_status=entry.status,
                coverage_reason=entry.reason,
                depth=entry.depth,
                origin=origin,
                is_estimate=is_est,
                rows=latest_rows,
                delta_7d_pct=delta_7d,
                sparkline_14d=spark,
                expected_range=base_rows.band() if base_rows else None,
                schema_change_report=graph_schema_change,
            )
        )

    return EvaluationOutput(
        findings=tuple(findings),
        notable=tuple(sorted(notable, key=lambda s: -s.strength)),
        pulse=tuple(pulse_entries),
        edge_shifts=tuple(edge_shifts),
        noisy=tuple(sorted(noisy)),
        suppressed_findings=suppressed_count,
    )


def _evaluate_scalar_rule(
    *,
    metric: str,
    name: str,
    bucket: str,
    value: float,
    delta: float,
    base: Baseline,
    unusual: bool,
    obj: str,
    field_name: str | None,
    upstream: str | None,
    primary_keys: Mapping[str, set[str]],
    series: ObservationSeries,
    by_obj: Mapping[str, CoverageEntry],
) -> tuple[str, str, str, bool, float | None] | None:
    change = _pct(value, base.median)
    if metric == "rows" and value == 0 and base.median > 0:
        return (
            "volume_shift",
            "stalled",
            f"No rows for {bucket} in {name}; baseline median is {base.median:g}/day.",
            not base.noisy,
            CERTAIN,
        )
    if metric == "rows":
        return (
            "volume_shift",
            "spike" if delta > 0 else "drop",
            f"{name}: {value:g} rows on {bucket} vs median {base.median:g} ({change}).",
            unusual and abs(delta) >= VOLUME_MIN_RELATIVE * base.median,
            None,
        )
    if metric == "null_rate" and abs(delta) >= 0.01:
        return (
            "quality_shift",
            "null_shift",
            f"{name}: null rate {value:.1%} vs baseline {base.median:.1%}.",
            unusual and abs(delta) >= NULL_MIN_DELTA,
            None,
        )
    if metric == "distinct" and field_name and primary_keys.get(obj) == {field_name}:
        rows = series.values.get((obj, None, "rows", None), {}).get(bucket, 0.0)
        if value < rows:
            return (
                "quality_shift",
                "duplicate_spike",
                f"{name}: {int(rows - value)} duplicate key values on {bucket}.",
                True,
                CERTAIN,
            )
    if metric == "distinct" and base.median >= 3 and value <= 0.5 * base.median:
        return (
            "quality_shift",
            "cardinality_collapse",
            f"{name}: {value:g} distinct values vs baseline {base.median:g}.",
            unusual,
            None,
        )
    if metric == "p50":
        return (
            "distribution_shift",
            "median_shift",
            f"{name}: median {value:g} vs baseline {base.median:g} ({change}).",
            unusual and abs(delta) >= MEDIAN_MIN_RELATIVE * abs(base.median),
            None,
        )
    if metric == "lineage_ratio" and upstream:
        up_label = by_obj[upstream].label if upstream in by_obj else upstream
        return (
            "flow_shift",
            "ratio_shift",
            f"{up_label} -> {by_obj[obj].label}: row ratio {value:.3f} "
            f"vs baseline {base.median:.3f} ({change}).",
            unusual and abs(delta) >= RATIO_MIN_DELTA,
            None,
        )
    return None


def _fold_findings(
    *,
    alerts: Sequence[Signal],
    day: date,
    by_obj: Mapping[str, CoverageEntry],
    edges: Sequence[tuple[str, str]],
    schema_change_reports: Mapping[str, str | None],
) -> tuple[list[Finding], list[dict[str, object]]]:
    by_object: dict[str, list[Signal]] = {}
    for sig in alerts:
        by_object.setdefault(sig.object_id, []).append(sig)

    children: dict[str, set[str]] = {}
    for up, down in edges:
        children.setdefault(up, set()).add(down)

    folded_children: dict[str, set[str]] = {}
    suppressed_downstream: set[str] = set()
    for up, sigs in by_object.items():
        if not sigs:
            continue
        for down in children.get(up, ()):
            if (
                down in by_object
                and down != up
                and all(s.category != "conservation" for s in by_object[down])
            ):
                folded_children.setdefault(up, set()).add(down)
                suppressed_downstream.add(down)

    findings: list[Finding] = []
    edge_shifts: list[dict[str, object]] = []
    day_tag = day.strftime("%Y%m%d")

    for obj, sigs in sorted(by_object.items()):
        if obj in suppressed_downstream:
            continue
        sigs_sorted = sorted(sigs, key=lambda s: (-s.strength, s.rule))
        lead = sigs_sorted[0]
        entry = by_obj.get(obj)
        short = (entry.label if entry else obj).replace(".", "_").replace("/", "_")
        fid = f"f_{day_tag}_{short}_{lead.category}_{lead.rule}"
        severity = (
            "high"
            if lead.strength >= HIGH_STRENGTH or lead.category == "conservation"
            else "medium"
        )
        downstream = tuple(sorted(folded_children.get(obj, ())))
        kind = "upstream_candidate" if downstream else "object_finding"
        schema_report = schema_change_reports.get(entry.graph) if entry else None
        findings.append(
            Finding(
                finding_id=fid,
                kind=kind,
                severity=severity,
                object_id=obj,
                category=lead.category,
                rule=lead.rule,
                field=lead.field,
                summary=lead.summary,
                origin=lead.origin,
                score=lead.score,
                signals=tuple(sigs_sorted),
                schema_change_report=schema_report,
                distribution_comparison=lead.distribution_comparison,
                downstream_affected=downstream,
                details=lead.details,
            )
        )
        for sig in sigs_sorted:
            if sig.upstream_object_id and sig.category in {"flow_shift", "conservation"}:
                delta_pct: float | None = None
                if sig.value is not None and sig.expected_range is not None:
                    mid = 0.5 * (sig.expected_range[0] + sig.expected_range[1])
                    if mid != 0:
                        delta_pct = round(100.0 * (sig.value - mid) / abs(mid), 2)
                edge_shifts.append(
                    {
                        "delta_pct": delta_pct,
                        "downstream_object_id": obj,
                        "expected_range": (
                            [sig.expected_range[0], sig.expected_range[1]]
                            if sig.expected_range is not None
                            else None
                        ),
                        "finding_id": fid,
                        "metric": (
                            sig.field
                            or ("mass_ratio" if sig.category == "conservation" else "rows")
                        ),
                        "ratio": sig.value,
                        "upstream_object_id": sig.upstream_object_id,
                    }
                )

    findings.sort(key=lambda f: (0 if f.severity == "high" else 1, -f.score, f.object_id))
    return findings, edge_shifts


def _retroactive_changes(
    series: ObservationSeries,
    key: Key,
    day: date,
    latest_runs: set[str],
    name: str,
    encoding: str | None = None,
) -> list[Signal]:
    result: list[Signal] = []
    hist = series.history.get(key, {})
    for b_str, entries in sorted(hist.items()):
        if len(entries) < 2:
            continue
        b_day = date.fromisoformat(b_str)
        # Only closed buckets, judged one day after they end (like daily buckets). A value
        # recorded before the month ended is not a baseline: the month was still filling up.
        if encoding in MONTH_ENCODINGS:
            month_over = next_month(b_day)
            if month_over + timedelta(days=1) > day:
                continue
            entries = [
                item
                for item in entries
                if (recorded := _run_day(item[0])) is not None and recorded >= month_over
            ]
            if len(entries) < 2:
                continue
        elif b_day >= day - timedelta(days=1):
            continue
        last_run, new_val = entries[-1]
        if latest_runs and last_run not in latest_runs:
            continue
        _, prev_val = entries[-2]
        denom = max(abs(prev_val), 1.0)
        if abs(new_val - prev_val) / denom > RETRO_MIN_RELATIVE:
            result.append(
                Signal(
                    key[0],
                    "volume_shift",
                    "retroactive_change",
                    CERTAIN,
                    CERTAIN,
                    f"{name}: closed bucket {b_str} changed retroactively "
                    f"from {prev_val:g} to {new_val:g}.",
                    "window_query",
                    value=new_val,
                    expected_range=(prev_val, prev_val),
                )
            )
    return result


def _preserving_edges(
    series: ObservationSeries,
    day: date,
    edges: Sequence[tuple[str, str]],
    ignored: set[tuple[str, str | None, str]],
) -> set[tuple[str, str]]:
    preserving: set[tuple[str, str]] = set()
    for up, down in edges:
        points = series.values.get((down, None, "lineage_ratio", up), {})
        skip = {b for o, m, b in ignored if o == down and m in (None, "lineage_ratio")}
        window = _window_buckets(points, day, skip)
        if len(window) >= MIN_BASELINE_POINTS:
            med = statistics.median(points[b] for b in window)
            if GRAIN_RATIO[0] <= med <= GRAIN_RATIO[1]:
                preserving.add((up, down))
    return preserving


def _window_buckets(
    buckets: Iterable[str], day: date, skip: set[str], *, monthly: bool = False
) -> list[str]:
    start = day - timedelta(days=BASELINE_MONTHS_DAYS if monthly else BASELINE_DAYS)
    return sorted(
        b for b in buckets if start <= date.fromisoformat(b) < day and b not in skip
    )


def _delta_7d(row_series: dict[str, float], day: date, snaps: list[float]) -> float | None:
    if row_series:
        recent = [
            row_series[(day - timedelta(days=i)).isoformat()]
            for i in range(7)
            if (day - timedelta(days=i)).isoformat() in row_series
        ]
        prior = [
            row_series[(day - timedelta(days=i)).isoformat()]
            for i in range(7, 14)
            if (day - timedelta(days=i)).isoformat() in row_series
        ]
        if recent and prior and sum(prior) > 0:
            return round(100.0 * (sum(recent) - sum(prior)) / sum(prior), 2)
    if len(snaps) >= 2 and snaps[-2] > 0:
        return round(100.0 * (snaps[-1] - snaps[-2]) / snaps[-2], 2)
    return None


def _pct(value: float, reference: float) -> str:
    if reference == 0:
        return "n/a"
    return f"{100.0 * (value - reference) / abs(reference):+.1f}%"
