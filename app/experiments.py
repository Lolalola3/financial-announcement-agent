"""Typed, offline-only contracts for prompt and post-freeze experiments.

This module deliberately does not execute model calls or read the database.  It
turns the frozen experiment decisions into fail-closed plans and derives reports
only from caller-supplied, secret-safe observations.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from enum import StrEnum
from statistics import fmean, pstdev
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Hash64 = str
PromptVariant = Literal["A", "B"]
ABDataset = Literal["dev", "challenge"]
ExperimentStatus = Literal["pending", "ready", "running", "completed"]

BASELINE_PROMPT_VERSION: Literal["extract.evidence.v6"] = "extract.evidence.v6"
BASELINE_SCHEMA_VERSION: Literal["extraction.v1"] = "extraction.v1"
CANDIDATE_PROMPT_VERSION: Literal["extract.evidence.v7"] = "extract.evidence.v7"
CANDIDATE_SCHEMA_VERSION: Literal["extraction.v2"] = "extraction.v2"
COVERAGE_START = date(2026, 1, 1)
COVERAGE_END = date(2026, 8, 12)


class BudgetStopReason(StrEnum):
    """Auditable reason why no further provider call may be started."""

    CALL_LIMIT = "call_limit"
    INPUT_TOKEN_LIMIT = "input_token_limit"
    OUTPUT_TOKEN_LIMIT = "output_token_limit"
    MANUAL_STOP = "manual_stop"


class ExperimentBudget(BaseModel):
    """Hard total budget shared by the A/B and stability experiments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_calls: Literal[120] = 120
    max_input_tokens: Literal[400_000] = 400_000
    max_output_tokens: Literal[120_000] = 120_000

    def consume(
        self,
        usage: ExperimentUsage,
        *,
        calls: int = 1,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> ExperimentUsage:
        """Delegate to :meth:`ExperimentUsage.consume` for call-site readability."""

        return usage.consume(
            self,
            calls=calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )


class ExperimentUsage(BaseModel):
    """Immutable usage ledger; reaching any cap stops subsequent consumption."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    stopped: bool = False
    stop_reasons: tuple[BudgetStopReason, ...] = ()

    @model_validator(mode="after")
    def stopped_shape_is_consistent(self) -> Self:
        if self.stopped != bool(self.stop_reasons):
            raise ValueError("stopped and stop_reasons must be set together")
        if len(set(self.stop_reasons)) != len(self.stop_reasons):
            raise ValueError("stop_reasons must be unique")
        return self

    def can_start_call(self, budget: ExperimentBudget) -> bool:
        """Return whether a further provider call can be started safely."""

        return not self.stopped and self.calls < budget.max_calls

    def consume(
        self,
        budget: ExperimentBudget,
        *,
        calls: int = 1,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> ExperimentUsage:
        """Record actual usage and stop at every reached or exceeded hard cap.

        Token usage is known only after a response, so the final call is retained
        even when it crosses a token cap.  A stopped ledger rejects all later use.
        """

        if self.stopped:
            raise RuntimeError("experiment budget is already stopped")
        if calls < 0 or input_tokens < 0 or output_tokens < 0:
            raise ValueError("usage increments must be non-negative")
        if calls == 0 and (input_tokens or output_tokens):
            raise ValueError("tokens cannot be consumed without a provider call")
        new_calls = self.calls + calls
        new_input = self.input_tokens + input_tokens
        new_output = self.output_tokens + output_tokens
        reasons: list[BudgetStopReason] = []
        if new_calls >= budget.max_calls:
            reasons.append(BudgetStopReason.CALL_LIMIT)
        if new_input >= budget.max_input_tokens:
            reasons.append(BudgetStopReason.INPUT_TOKEN_LIMIT)
        if new_output >= budget.max_output_tokens:
            reasons.append(BudgetStopReason.OUTPUT_TOKEN_LIMIT)
        return ExperimentUsage(
            calls=new_calls,
            input_tokens=new_input,
            output_tokens=new_output,
            stopped=bool(reasons),
            stop_reasons=tuple(reasons),
        )

    def stop(self, reason: BudgetStopReason = BudgetStopReason.MANUAL_STOP) -> ExperimentUsage:
        """Stop explicitly without changing the measured usage."""

        reasons = tuple(dict.fromkeys((*self.stop_reasons, reason)))
        return self.model_copy(update={"stopped": True, "stop_reasons": reasons})


class ABRunSpec(BaseModel):
    """One position in the deterministic, counterbalanced execution schedule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence: int = Field(ge=1)
    dataset: ABDataset
    record_id: str = Field(min_length=1)
    variant: PromptVariant
    prompt_version: str
    schema_version: str


class ABPlan(BaseModel):
    """Frozen dev-only A/B plan; challenge cases are reported separately."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str = Field(min_length=1, max_length=64)
    baseline_prompt_version: Literal["extract.evidence.v6"] = BASELINE_PROMPT_VERSION
    baseline_schema_version: Literal["extraction.v1"] = BASELINE_SCHEMA_VERSION
    candidate_prompt_version: Literal["extract.evidence.v7"] = CANDIDATE_PROMPT_VERSION
    candidate_schema_version: Literal["extraction.v2"] = CANDIDATE_SCHEMA_VERSION
    dev_record_ids: tuple[str, ...] = Field(min_length=20, max_length=20)
    challenge_record_ids: tuple[str, ...] = ()
    frozen_record_ids: tuple[str, ...] = Field(min_length=1)
    interleaved: Literal[True] = True
    budget: ExperimentBudget = Field(default_factory=ExperimentBudget)

    @model_validator(mode="after")
    def sets_are_unique_and_disjoint(self) -> Self:
        named_sets = {
            "dev": self.dev_record_ids,
            "challenge": self.challenge_record_ids,
            "frozen": self.frozen_record_ids,
        }
        for name, values in named_sets.items():
            if len(values) != len(set(values)):
                raise ValueError(f"{name} record ids must be unique")
        if set(self.dev_record_ids) & set(self.challenge_record_ids):
            raise ValueError("challenge records must be separate from dev")
        selected = set(self.dev_record_ids) | set(self.challenge_record_ids)
        if selected & set(self.frozen_record_ids):
            raise ValueError("frozen-test records are forbidden in A/B experiments")
        if 2 * len(selected) > self.budget.max_calls:
            raise ValueError("minimum paired schedule already exceeds the call budget")
        return self

    def schedule(self, dataset: ABDataset) -> tuple[ABRunSpec, ...]:
        """Return alternating A/B order, reversing first variant per record."""

        record_ids = self.dev_record_ids if dataset == "dev" else self.challenge_record_ids
        rows: list[ABRunSpec] = []
        for index, record_id in enumerate(record_ids):
            order: tuple[PromptVariant, PromptVariant] = (
                ("A", "B") if index % 2 == 0 else ("B", "A")
            )
            for variant in order:
                rows.append(
                    ABRunSpec(
                        sequence=len(rows) + 1,
                        dataset=dataset,
                        record_id=record_id,
                        variant=variant,
                        prompt_version=(
                            self.baseline_prompt_version
                            if variant == "A"
                            else self.candidate_prompt_version
                        ),
                        schema_version=(
                            self.baseline_schema_version
                            if variant == "A"
                            else self.candidate_schema_version
                        ),
                    )
                )
        return tuple(rows)


class ABMetrics(BaseModel):
    """Per-record quality inputs used for paired candidate-minus-baseline deltas."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_valid: bool
    classification_correct: bool
    key_field_precision: float = Field(ge=0.0, le=1.0)
    key_field_recall: float = Field(ge=0.0, le=1.0)
    key_field_f1: float = Field(ge=0.0, le=1.0)
    numeric_accuracy: float = Field(ge=0.0, le=1.0)
    evidence_support_rate: float = Field(ge=0.0, le=1.0)
    unsupported_fact_claim_rate: float = Field(ge=0.0, le=1.0)


class ABObservation(BaseModel):
    """One cache-free provider observation for one record and prompt variant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str = Field(min_length=1, max_length=64)
    dataset: ABDataset
    record_id: str = Field(min_length=1)
    variant: PromptVariant
    prompt_version: str = Field(min_length=1)
    schema_version: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    provider_call_id: str = Field(min_length=1)
    provider_call_count: int = Field(default=1, ge=1)
    logical_input_hash: Hash64 = Field(pattern=r"^[0-9a-f]{64}$")
    metrics: ABMetrics
    repair_count: int = Field(ge=0, le=1)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def version_matches_variant(self) -> Self:
        expected = (
            (BASELINE_PROMPT_VERSION, BASELINE_SCHEMA_VERSION)
            if self.variant == "A"
            else (CANDIDATE_PROMPT_VERSION, CANDIDATE_SCHEMA_VERSION)
        )
        if (self.prompt_version, self.schema_version) != expected:
            raise ValueError("prompt/schema versions do not match A=v6/v1 or B=v7/v2")
        return self


class ABMetricDelta(BaseModel):
    """Candidate B minus baseline A; lower is better only for unsupported rate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_valid: float
    classification_correct: float
    key_field_precision: float
    key_field_recall: float
    key_field_f1: float
    numeric_accuracy: float
    evidence_support_rate: float
    unsupported_fact_claim_rate: float


class ABPairDelta(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset: ABDataset
    record_id: str
    baseline_provider_call_id: str
    candidate_provider_call_id: str
    logical_input_hash: Hash64
    delta: ABMetricDelta


class VariantCost(BaseModel):
    """Token/call/latency cost; no monetary cost is invented without a price source."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    calls: int = Field(ge=0)
    repairs: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: int = Field(ge=0)


class ABCostReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    baseline: VariantCost
    candidate: VariantCost
    delta_candidate_minus_baseline: VariantCost


class ABReport(BaseModel):
    """Complete paired report, with dev and challenge denominators kept separate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str
    dev_pairs: tuple[ABPairDelta, ...]
    challenge_pairs: tuple[ABPairDelta, ...]
    dev_mean_delta: ABMetricDelta
    challenge_mean_delta: ABMetricDelta | None
    cost: ABCostReport

    @classmethod
    def from_observations(
        cls, plan: ABPlan, observations: Iterable[ABObservation]
    ) -> ABReport:
        rows = tuple(observations)
        _validate_ab_observations(plan, rows)
        pairs_by_dataset: dict[ABDataset, tuple[ABPairDelta, ...]] = {}
        for dataset in ("dev", "challenge"):
            pairs_by_dataset[dataset] = _ab_pairs(dataset, rows)
        dev_pairs = pairs_by_dataset["dev"]
        challenge_pairs = pairs_by_dataset["challenge"]
        return cls(
            experiment_id=plan.experiment_id,
            dev_pairs=dev_pairs,
            challenge_pairs=challenge_pairs,
            dev_mean_delta=_mean_ab_delta(tuple(item.delta for item in dev_pairs)),
            challenge_mean_delta=(
                _mean_ab_delta(tuple(item.delta for item in challenge_pairs))
                if challenge_pairs
                else None
            ),
            cost=_ab_cost(rows),
        )


class StabilityPlan(BaseModel):
    """Candidate-only, cache-free stability experiment excluding frozen test rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str = Field(min_length=1, max_length=64)
    prompt_version: Literal["extract.evidence.v7"] = CANDIDATE_PROMPT_VERSION
    schema_version: Literal["extraction.v2"] = CANDIDATE_SCHEMA_VERSION
    record_ids: tuple[str, ...] = Field(min_length=10)
    repetitions: int = Field(default=3, ge=3)
    frozen_record_ids: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def records_are_valid(self) -> Self:
        if len(self.record_ids) != len(set(self.record_ids)):
            raise ValueError("stability record ids must be unique")
        if len(self.frozen_record_ids) != len(set(self.frozen_record_ids)):
            raise ValueError("frozen record ids must be unique")
        if set(self.record_ids) & set(self.frozen_record_ids):
            raise ValueError("frozen-test records are forbidden in stability runs")
        return self


class StabilityObservation(BaseModel):
    """One successful no-cache repetition of one identical logical input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str = Field(min_length=1, max_length=64)
    record_id: str = Field(min_length=1)
    repetition: int = Field(ge=1)
    prompt_version: Literal["extract.evidence.v7"] = CANDIDATE_PROMPT_VERSION
    schema_version: Literal["extraction.v2"] = CANDIDATE_SCHEMA_VERSION
    logical_input_hash: Hash64 = Field(pattern=r"^[0-9a-f]{64}$")
    provider_call_id: str = Field(min_length=1)
    provider_call_ids: tuple[str, ...] = Field(default=(), min_length=1)
    category: str = Field(min_length=1)
    direction: Literal["positive", "negative", "neutral", "mixed", "uncertain"]
    key_fact_hash: Hash64 = Field(pattern=r"^[0-9a-f]{64}$")
    importance: float | None = Field(default=None, ge=0.0, le=100.0)


class StabilityRecordReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str
    repetitions: int = Field(ge=3)
    category_flip: bool
    direction_flip: bool
    key_fact_flip: bool
    importance_range: float | None = Field(default=None, ge=0.0)
    importance_std: float | None = Field(default=None, ge=0.0)


class StabilityReport(BaseModel):
    """Flip rates plus population range/std for repeated candidate calls."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str
    records: tuple[StabilityRecordReport, ...]
    category_flip_rate: float = Field(ge=0.0, le=1.0)
    direction_flip_rate: float = Field(ge=0.0, le=1.0)
    key_fact_flip_rate: float = Field(ge=0.0, le=1.0)
    mean_importance_range: float | None = Field(default=None, ge=0.0)
    mean_importance_std: float | None = Field(default=None, ge=0.0)
    max_importance_range: float | None = Field(default=None, ge=0.0)

    @classmethod
    def from_observations(
        cls, plan: StabilityPlan, observations: Iterable[StabilityObservation]
    ) -> StabilityReport:
        rows = tuple(observations)
        grouped = _validate_stability_observations(plan, rows)
        reports: list[StabilityRecordReport] = []
        for record_id in plan.record_ids:
            record_rows = grouped[record_id]
            values = tuple(item.importance for item in record_rows)
            numeric = tuple(item for item in values if item is not None)
            complete_numeric = len(numeric) == len(values)
            reports.append(
                StabilityRecordReport(
                    record_id=record_id,
                    repetitions=len(record_rows),
                    category_flip=len({item.category for item in record_rows}) > 1,
                    direction_flip=len({item.direction for item in record_rows}) > 1,
                    key_fact_flip=len({item.key_fact_hash for item in record_rows}) > 1,
                    importance_range=(max(numeric) - min(numeric) if complete_numeric else None),
                    importance_std=(pstdev(numeric) if complete_numeric else None),
                )
            )
        ranges = tuple(
            item.importance_range for item in reports if item.importance_range is not None
        )
        stds = tuple(item.importance_std for item in reports if item.importance_std is not None)
        count = len(reports)
        return cls(
            experiment_id=plan.experiment_id,
            records=tuple(reports),
            category_flip_rate=sum(item.category_flip for item in reports) / count,
            direction_flip_rate=sum(item.direction_flip for item in reports) / count,
            key_fact_flip_rate=sum(item.key_fact_flip for item in reports) / count,
            mean_importance_range=fmean(ranges) if ranges else None,
            mean_importance_std=fmean(stds) if stds else None,
            max_importance_range=max(ranges) if ranges else None,
        )


class NaturalHoldoutPlan(BaseModel):
    """Post-freeze natural-flow window, independent of all earlier corpus dates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str = Field(min_length=1, max_length=64)
    candidate_prompt_version: Literal["extract.evidence.v7"] = CANDIDATE_PROMPT_VERSION
    candidate_schema_version: Literal["extraction.v2"] = CANDIDATE_SCHEMA_VERSION
    candidate_frozen_at: datetime
    coverage_start: date = COVERAGE_START
    coverage_end: date = COVERAGE_END
    trading_days: tuple[date, ...] = ()
    minimum_records: Literal[20] = 20
    natural_order: Literal[True] = True

    @model_validator(mode="after")
    def dates_are_post_freeze_and_ordered(self) -> Self:
        if self.candidate_frozen_at.tzinfo is None:
            raise ValueError("candidate_frozen_at must be timezone-aware")
        if self.coverage_start > self.coverage_end:
            raise ValueError("coverage date window is invalid")
        if (self.coverage_start, self.coverage_end) != (COVERAGE_START, COVERAGE_END):
            raise ValueError("coverage window is frozen at 2026-01-01..2026-08-12")
        if tuple(sorted(set(self.trading_days))) != self.trading_days:
            raise ValueError("trading_days must be unique and naturally ordered")
        earliest = max(self.coverage_end, self.candidate_frozen_at.date())
        if any(day <= earliest for day in self.trading_days):
            raise ValueError("holdout trading days must be after freeze and coverage windows")
        return self


class NaturalHoldoutRecord(BaseModel):
    """One natural source record; no class balancing or hand selection is allowed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1)
    trading_day: date
    source_position: int = Field(ge=1)
    publish_at: datetime
    content_sha256: Hash64 = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["pending", "succeeded", "failed", "manual_review"] = "pending"
    error_code: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def timestamp_and_status_are_consistent(self) -> Self:
        if self.publish_at.tzinfo is None:
            raise ValueError("publish_at must be timezone-aware")
        if self.publish_at.date() != self.trading_day:
            raise ValueError("publish_at date must equal trading_day")
        if self.status == "failed" and self.error_code is None:
            raise ValueError("failed records require an error_code")
        if self.status != "failed" and self.error_code is not None:
            raise ValueError("only failed records may contain an error_code")
        return self


class NaturalHoldoutDay(BaseModel):
    """Source-side completeness assertion for one entire trading day."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trading_day: date
    complete: bool
    expected_record_count: int = Field(ge=0)


class NaturalHoldoutReport(BaseModel):
    """Natural holdout readiness and E2E status without pretending it is gold."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str
    status: ExperimentStatus
    records: tuple[NaturalHoldoutRecord, ...]
    days: tuple[NaturalHoldoutDay, ...]
    record_count: int = Field(ge=0)
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=0)
    manual_review: int = Field(ge=0)
    pending: int = Field(ge=0)
    e2e_success_rate: float | None = Field(default=None, ge=0.0, le=1.0)

    @classmethod
    def from_records(
        cls,
        plan: NaturalHoldoutPlan,
        records: Iterable[NaturalHoldoutRecord],
        days: Iterable[NaturalHoldoutDay],
    ) -> NaturalHoldoutReport:
        record_rows = tuple(records)
        day_rows = tuple(days)
        _validate_holdout(plan, record_rows, day_rows)
        counts = {
            status: sum(item.status == status for item in record_rows)
            for status in ("succeeded", "failed", "manual_review", "pending")
        }
        all_days_complete = bool(day_rows) and all(item.complete for item in day_rows)
        enough = len(record_rows) >= plan.minimum_records
        pending = counts["pending"]
        if not all_days_complete or not enough:
            status: ExperimentStatus = "pending"
        elif pending == len(record_rows):
            status = "ready"
        elif pending:
            status = "running"
        else:
            status = "completed"
        evaluated = len(record_rows) - pending
        return cls(
            plan_id=plan.plan_id,
            status=status,
            records=record_rows,
            days=day_rows,
            record_count=len(record_rows),
            succeeded=counts["succeeded"],
            failed=counts["failed"],
            manual_review=counts["manual_review"],
            pending=pending,
            e2e_success_rate=(counts["succeeded"] / evaluated if evaluated else None),
        )


def _metric_values(metrics: ABMetrics) -> tuple[float, ...]:
    return (
        float(metrics.schema_valid),
        float(metrics.classification_correct),
        metrics.key_field_precision,
        metrics.key_field_recall,
        metrics.key_field_f1,
        metrics.numeric_accuracy,
        metrics.evidence_support_rate,
        metrics.unsupported_fact_claim_rate,
    )


def _delta(candidate: ABMetrics, baseline: ABMetrics) -> ABMetricDelta:
    values = tuple(
        candidate_value - baseline_value
        for candidate_value, baseline_value in zip(
            _metric_values(candidate), _metric_values(baseline), strict=True
        )
    )
    return ABMetricDelta(**dict(zip(ABMetricDelta.model_fields, values, strict=True)))


def _mean_ab_delta(deltas: tuple[ABMetricDelta, ...]) -> ABMetricDelta:
    if not deltas:
        raise ValueError("at least one paired delta is required")
    values = {
        field: fmean(float(getattr(item, field)) for item in deltas)
        for field in ABMetricDelta.model_fields
    }
    return ABMetricDelta(**values)


def _validate_ab_observations(plan: ABPlan, rows: tuple[ABObservation, ...]) -> None:
    if any(item.experiment_id != plan.experiment_id for item in rows):
        raise ValueError("A/B observations reference another experiment")
    if len({item.provider_call_id for item in rows}) != len(rows):
        raise ValueError("A/B provider_call_id values must be unique")
    expected = (*plan.schedule("dev"), *plan.schedule("challenge"))
    expected_keys = {(item.dataset, item.record_id, item.variant) for item in expected}
    actual_keys = {(item.dataset, item.record_id, item.variant) for item in rows}
    if len(actual_keys) != len(rows) or actual_keys != expected_keys:
        raise ValueError("A/B observations must contain exactly one complete pair per planned row")
    expected_sequence = {
        (item.dataset, item.record_id, item.variant): item.sequence for item in expected
    }
    for item in rows:
        key = (item.dataset, item.record_id, item.variant)
        if item.sequence != expected_sequence[key]:
            raise ValueError("A/B observation sequence violates the interleaved plan")


def _ab_pairs(dataset: ABDataset, rows: tuple[ABObservation, ...]) -> tuple[ABPairDelta, ...]:
    grouped: defaultdict[str, dict[PromptVariant, ABObservation]] = defaultdict(dict)
    for item in rows:
        if item.dataset == dataset:
            grouped[item.record_id][item.variant] = item
    pairs: list[ABPairDelta] = []
    for record_id, variants in grouped.items():
        baseline = variants["A"]
        candidate = variants["B"]
        if baseline.logical_input_hash != candidate.logical_input_hash:
            raise ValueError("paired A/B observations must share a logical_input_hash")
        pairs.append(
            ABPairDelta(
                dataset=dataset,
                record_id=record_id,
                baseline_provider_call_id=baseline.provider_call_id,
                candidate_provider_call_id=candidate.provider_call_id,
                logical_input_hash=baseline.logical_input_hash,
                delta=_delta(candidate.metrics, baseline.metrics),
            )
        )
    return tuple(pairs)


def _variant_cost(rows: tuple[ABObservation, ...], variant: PromptVariant) -> VariantCost:
    selected = tuple(item for item in rows if item.variant == variant)
    return VariantCost(
        calls=sum(item.provider_call_count for item in selected),
        repairs=sum(item.repair_count for item in selected),
        input_tokens=sum(item.input_tokens for item in selected),
        output_tokens=sum(item.output_tokens for item in selected),
        latency_ms=sum(item.latency_ms for item in selected),
    )


def _ab_cost(rows: tuple[ABObservation, ...]) -> ABCostReport:
    baseline = _variant_cost(rows, "A")
    candidate = _variant_cost(rows, "B")
    return ABCostReport(
        baseline=baseline,
        candidate=candidate,
        delta_candidate_minus_baseline=VariantCost(
            calls=abs(candidate.calls - baseline.calls),
            repairs=abs(candidate.repairs - baseline.repairs),
            input_tokens=abs(candidate.input_tokens - baseline.input_tokens),
            output_tokens=abs(candidate.output_tokens - baseline.output_tokens),
            latency_ms=abs(candidate.latency_ms - baseline.latency_ms),
        ),
    )


def _validate_stability_observations(
    plan: StabilityPlan, rows: tuple[StabilityObservation, ...]
) -> Mapping[str, tuple[StabilityObservation, ...]]:
    if any(item.experiment_id != plan.experiment_id for item in rows):
        raise ValueError("stability observations reference another experiment")
    all_call_ids = tuple(
        call_id
        for item in rows
        for call_id in (item.provider_call_ids or (item.provider_call_id,))
    )
    if len(set(all_call_ids)) != len(all_call_ids):
        raise ValueError("every stability repetition requires a different provider_call_id")
    grouped_mutable: defaultdict[str, list[StabilityObservation]] = defaultdict(list)
    for item in rows:
        if item.record_id not in plan.record_ids:
            raise ValueError("unplanned stability record")
        grouped_mutable[item.record_id].append(item)
    grouped: dict[str, tuple[StabilityObservation, ...]] = {}
    for record_id in plan.record_ids:
        record_rows = tuple(sorted(grouped_mutable[record_id], key=lambda item: item.repetition))
        if tuple(item.repetition for item in record_rows) != tuple(
            range(1, plan.repetitions + 1)
        ):
            raise ValueError("each stability record requires repetitions 1..N exactly once")
        if len({item.logical_input_hash for item in record_rows}) != 1:
            raise ValueError("repetitions must reuse the same logical_input_hash")
        grouped[record_id] = record_rows
    return grouped


def _validate_holdout(
    plan: NaturalHoldoutPlan,
    records: tuple[NaturalHoldoutRecord, ...],
    days: tuple[NaturalHoldoutDay, ...],
) -> None:
    if tuple(item.trading_day for item in days) != plan.trading_days:
        raise ValueError("day completeness rows must exactly follow planned trading days")
    if len({item.record_id for item in records}) != len(records):
        raise ValueError("natural holdout record ids must be unique")
    if any(item.trading_day not in plan.trading_days for item in records):
        raise ValueError("record falls outside the planned holdout days")
    if any(item.publish_at <= plan.candidate_frozen_at for item in records):
        raise ValueError("holdout records must be published after candidate freeze")
    day_index = {day: index for index, day in enumerate(plan.trading_days)}
    natural_keys = tuple((day_index[item.trading_day], item.source_position) for item in records)
    if natural_keys != tuple(sorted(natural_keys)):
        raise ValueError("holdout records must preserve natural source order")
    by_day: defaultdict[date, list[NaturalHoldoutRecord]] = defaultdict(list)
    for item in records:
        by_day[item.trading_day].append(item)
    for day in days:
        day_records = by_day[day.trading_day]
        positions = tuple(item.source_position for item in day_records)
        if day.complete:
            if len(day_records) != day.expected_record_count:
                raise ValueError("complete day count does not match expected source count")
            if positions != tuple(range(1, day.expected_record_count + 1)):
                raise ValueError("complete day must contain every natural source position")
        elif len(day_records) > day.expected_record_count:
            raise ValueError("incomplete day cannot exceed its expected source count")


def finite_metric(value: float) -> float:
    """Small public guard useful to ingestion code before constructing observations."""

    if not math.isfinite(value):
        raise ValueError("experiment metrics must be finite")
    return value
