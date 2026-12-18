"""``tarel.metrics``: scoped metrics over existing measures, with aggregation guardrails."""

from __future__ import annotations

from tarel.metrics.application import (
    check_metrics_use_case,
    list_metric_candidates_use_case,
    list_metrics_use_case,
    load_metrics_use_case,
    pin_metric_use_case,
    review_metric_use_case,
    show_metric_use_case,
    unpin_metric_use_case,
)
from tarel.metrics.contracts import ScopedMetricDocument
from tarel.metrics.reports import (
    MetricCandidates,
    MetricChange,
    MetricCheckReport,
    MetricListing,
    MetricResolution,
)
from tarel.sdk._base import RuntimeAPI


class MetricsAPI(RuntimeAPI):
    """Descriptive metric metadata; TAREL never computes a metric."""

    def pin(
        self,
        workspace: str,
        *,
        name: str,
        object_ref: str,
        fields: tuple[str, ...],
        default_aggregation: str,
        additivity: str,
        system: str | None = None,
        zone: str | None = None,
        time_aggregation: str | None = None,
        time_field: str | None = None,
        currency_field: str | None = None,
        weight_field: str | None = None,
        unit: str | None = None,
        ratio_hint: str | None = None,
        sign_convention: str | None = None,
        authority: str = "operational",
        grain: str | None = None,
        description: str = "",
        synonyms: tuple[str, ...] = (),
        caveats: tuple[str, ...] = (),
        fanout_warnings: tuple[str, ...] = (),
        concept_key: str | None = None,
        metric_id: str | None = None,
        state: str = "draft",
        provenance: str = "human",
        replace_existing: bool = False,
        expected_revision: str | None = None,
    ) -> MetricChange:
        return pin_metric_use_case(
            workspace,
            name=name,
            object_ref=object_ref,
            fields=fields,
            default_aggregation=default_aggregation,
            additivity=additivity,
            system=system,
            zone=zone,
            time_aggregation=time_aggregation,
            time_field=time_field,
            currency_field=currency_field,
            weight_field=weight_field,
            unit=unit,
            ratio_hint=ratio_hint,
            sign_convention=sign_convention,
            authority=authority,
            grain=grain,
            description=description,
            synonyms=synonyms,
            caveats=caveats,
            fanout_warnings=fanout_warnings,
            concept_key=concept_key,
            metric_id=metric_id,
            state=state,
            provenance=provenance,
            replace_existing=replace_existing,
            expected_revision=expected_revision,
            runtime=self._runtime,
        )

    def unpin(
        self, workspace: str, metric_id: str, *, expected_revision: str | None = None
    ) -> MetricChange:
        return unpin_metric_use_case(
            workspace, metric_id, expected_revision=expected_revision, runtime=self._runtime
        )

    def review(
        self, workspace: str, metric_id: str, *, decision: str, reason: str, expected_revision: str
    ) -> MetricChange:
        return review_metric_use_case(
            workspace,
            metric_id,
            decision=decision,
            reason=reason,
            expected_revision=expected_revision,
            runtime=self._runtime,
        )

    def list(
        self,
        workspace: str,
        *,
        system: str | None = None,
        zone: str | None = None,
        concept_key: str | None = None,
        authority: str | None = None,
        states: frozenset[str] | None = None,
    ) -> MetricListing:
        return list_metrics_use_case(
            workspace,
            system=system,
            zone=zone,
            concept_key=concept_key,
            authority=authority,
            states=states,
            runtime=self._runtime,
        )

    def show(
        self, workspace: str, term: str, *, system: str | None = None, zone: str | None = None
    ) -> MetricResolution:
        return show_metric_use_case(
            workspace, term, system=system, zone=zone, runtime=self._runtime
        )

    def candidates(
        self,
        workspace: str,
        *,
        system: str | None = None,
        zone: str | None = None,
        limit: int = 20,
    ) -> MetricCandidates:
        return list_metric_candidates_use_case(
            workspace, system=system, zone=zone, limit=limit, runtime=self._runtime
        )

    def check(self, workspace: str) -> MetricCheckReport:
        return check_metrics_use_case(workspace, runtime=self._runtime)

    def load(self, workspace: str) -> ScopedMetricDocument:
        return load_metrics_use_case(workspace, runtime=self._runtime)
