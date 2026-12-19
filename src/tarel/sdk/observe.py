"""SDK facade for integrated TAREL observation (1:1 parity with `tarel observe`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from tarel.observe.application import (
    observe_add_conservation_use_case,
    observe_coverage_use_case,
    observe_digest_use_case,
    observe_get_policy_use_case,
    observe_ignore_use_case,
    observe_list_ignores_use_case,
    observe_remove_conservation_use_case,
    observe_run_use_case,
    observe_set_policy_use_case,
    observe_set_source_policy_use_case,
    observe_unignore_use_case,
)
from tarel.observe.contracts import (
    IgnoredWindow,
    ObserveCoverageResult,
    ObserveDigestResult,
    ObserveIgnoreResult,
    ObserveRunResult,
)
from tarel.sdk._base import RuntimeAPI


class ObserveAPI(RuntimeAPI):
    """Run aggregate-only observations, inspect coverage honesty, and read digests."""

    def run(
        self,
        *,
        graphs: Sequence[str] = (),
        workspace: str | None = None,
        systems: Sequence[str] = (),
        areas: Sequence[str] = (),
        zones: Sequence[str] = (),
        lookback_days: int = 7,
        as_of: str | None = None,
        max_level: str | None = None,
        force_stage2: bool = False,
        include_draft_observe: bool = False,
    ) -> ObserveRunResult:
        return observe_run_use_case(
            graphs=graphs,
            workspace=workspace,
            systems=systems,
            areas=areas,
            zones=zones,
            lookback_days=lookback_days,
            as_of=as_of,
            max_level=max_level,
            force_stage2=force_stage2,
            include_draft_observe=include_draft_observe,
            runtime=self._runtime,
        )

    def digest(
        self,
        *,
        graphs: Sequence[str] = (),
        workspace: str | None = None,
        systems: Sequence[str] = (),
        areas: Sequence[str] = (),
        zones: Sequence[str] = (),
        as_of: str | None = None,
        include_notable: bool = False,
        compact: bool = False,
        max_entries: int | None = None,
        status_filter: str | None = None,
    ) -> ObserveDigestResult:
        return observe_digest_use_case(
            graphs=graphs,
            workspace=workspace,
            systems=systems,
            areas=areas,
            zones=zones,
            as_of=as_of,
            include_notable=include_notable,
            compact=compact,
            max_entries=max_entries,
            status_filter=status_filter,
            runtime=self._runtime,
        )

    def coverage(
        self,
        *,
        graphs: Sequence[str] = (),
        workspace: str | None = None,
        systems: Sequence[str] = (),
        areas: Sequence[str] = (),
        zones: Sequence[str] = (),
        compact: bool = False,
        max_entries: int | None = None,
        status_filter: str | None = None,
    ) -> ObserveCoverageResult:
        return observe_coverage_use_case(
            graphs=graphs,
            workspace=workspace,
            systems=systems,
            areas=areas,
            zones=zones,
            compact=compact,
            max_entries=max_entries,
            status_filter=status_filter,
            runtime=self._runtime,
        )

    def ignore(
        self,
        *,
        object_ids: Sequence[str],
        bucket_date: str,
        reason: str,
        metric: str | None = None,
    ) -> ObserveIgnoreResult:
        return observe_ignore_use_case(
            object_ids=object_ids,
            bucket_date=bucket_date,
            reason=reason,
            metric=metric,
            runtime=self._runtime,
        )

    def list_ignores(
        self,
        *,
        object_id: str | None = None,
        bucket_date: str | None = None,
    ) -> list[IgnoredWindow]:
        return observe_list_ignores_use_case(
            object_id=object_id,
            bucket_date=bucket_date,
            runtime=self._runtime,
        )

    def unignore(
        self,
        *,
        object_id: str | None = None,
        bucket_date: str | None = None,
        metric: str | None = None,
        ignore_id: int | None = None,
    ) -> dict[str, object]:
        return observe_unignore_use_case(
            object_id=object_id,
            bucket_date=bucket_date,
            metric=metric,
            ignore_id=ignore_id,
            runtime=self._runtime,
        )

    def get_policy(
        self,
        graph: str,
        object_id: str,
        *,
        include_draft_observe: bool = False,
    ) -> dict[str, object]:
        return observe_get_policy_use_case(
            graph=graph,
            object_id=object_id,
            include_draft_observe=include_draft_observe,
            runtime=self._runtime,
        )

    def set_policy(
        self,
        graph: str,
        object_id: str,
        *,
        level: str | None = None,
        cadence: str | None = None,
        time_field: str | None = None,
        time_encoding: str | None = None,
        min_cohort_size: int | None = None,
        validate: bool = True,
    ) -> dict[str, object]:
        return observe_set_policy_use_case(
            graph=graph,
            object_id=object_id,
            level=level,
            cadence=cadence,
            time_field=time_field,
            time_encoding=time_encoding,
            min_cohort_size=min_cohort_size,
            validate=validate,
            runtime=self._runtime,
        )

    def set_source_policy(
        self,
        source: str,
        *,
        default_level: str | None = None,
        max_level: str | None = None,
        cadence: str | None = None,
        min_cohort_size: int | None = None,
        budget: Mapping[str, float | int] | None = None,
        clear: bool = False,
    ) -> dict[str, object]:
        """Merge source-wide defaults and the cost budget; permissions are never widened."""
        return observe_set_source_policy_use_case(
            source=source,
            default_level=default_level,
            max_level=max_level,
            cadence=cadence,
            min_cohort_size=min_cohort_size,
            budget=dict(budget) if budget else None,
            clear=clear,
            runtime=self._runtime,
        )

    def add_conservation(
        self,
        graph: str,
        downstream_object_id: str,
        *,
        upstream_object_id: str,
        upstream_field: str,
        downstream_field: str,
        grain: str = "total",
        mode: str = "exact",
        tolerance: float = 0.001,
        validate: bool = True,
    ) -> dict[str, object]:
        return observe_add_conservation_use_case(
            graph=graph,
            downstream_object_id=downstream_object_id,
            upstream_object_id=upstream_object_id,
            upstream_field=upstream_field,
            downstream_field=downstream_field,
            grain=grain,
            mode=mode,
            tolerance=tolerance,
            validate=validate,
            runtime=self._runtime,
        )

    def remove_conservation(
        self,
        graph: str,
        downstream_object_id: str,
        *,
        upstream_object_id: str | None = None,
        upstream_field: str | None = None,
        downstream_field: str | None = None,
        remove_all: bool = False,
    ) -> dict[str, object]:
        return observe_remove_conservation_use_case(
            graph=graph,
            downstream_object_id=downstream_object_id,
            upstream_object_id=upstream_object_id,
            upstream_field=upstream_field,
            downstream_field=downstream_field,
            remove_all=remove_all,
            runtime=self._runtime,
        )
