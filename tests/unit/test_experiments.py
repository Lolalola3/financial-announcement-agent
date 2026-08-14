from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from app.experiments import (
    ABMetrics,
    ABObservation,
    ABPlan,
    ABReport,
    BudgetStopReason,
    ExperimentBudget,
    ExperimentUsage,
    NaturalHoldoutDay,
    NaturalHoldoutPlan,
    NaturalHoldoutRecord,
    NaturalHoldoutReport,
    StabilityObservation,
    StabilityPlan,
    StabilityReport,
)

HASH = "a" * 64
FROZEN = ("frozen-1",)
DEV = tuple(f"dev-{index}" for index in range(20))


def test_budget_stops_at_hard_caps_and_rejects_later_use() -> None:
    budget = ExperimentBudget()
    usage = budget.consume(
        ExperimentUsage(), calls=120, input_tokens=400_000, output_tokens=5
    )
    assert usage.stopped
    assert usage.stop_reasons == (
        BudgetStopReason.CALL_LIMIT,
        BudgetStopReason.INPUT_TOKEN_LIMIT,
    )
    assert not usage.can_start_call(budget)
    with pytest.raises(RuntimeError, match="already stopped"):
        usage.consume(budget)


def test_ab_plan_freezes_versions_interleaves_and_excludes_frozen() -> None:
    plan = ABPlan(experiment_id="ab-1", dev_record_ids=DEV, frozen_record_ids=FROZEN)
    schedule = plan.schedule("dev")
    assert len(schedule) == 40
    assert [item.variant for item in schedule[:4]] == ["A", "B", "B", "A"]
    assert schedule[0].prompt_version == "extract.evidence.v6"
    assert schedule[1].schema_version == "extraction.v2"
    with pytest.raises(ValidationError, match="frozen-test"):
        ABPlan(
            experiment_id="bad",
            dev_record_ids=(*DEV[:-1], "frozen-1"),
            frozen_record_ids=FROZEN,
        )


def _metrics(value: float) -> ABMetrics:
    return ABMetrics(
        schema_valid=True,
        classification_correct=True,
        key_field_precision=value,
        key_field_recall=value,
        key_field_f1=value,
        numeric_accuracy=value,
        evidence_support_rate=value,
        unsupported_fact_claim_rate=1 - value,
    )


def test_ab_report_requires_complete_pairs_and_reports_delta_and_cost() -> None:
    plan = ABPlan(experiment_id="ab-1", dev_record_ids=DEV, frozen_record_ids=FROZEN)
    rows = []
    for spec in plan.schedule("dev"):
        rows.append(
            ABObservation(
                experiment_id="ab-1",
                dataset="dev",
                record_id=spec.record_id,
                variant=spec.variant,
                prompt_version=spec.prompt_version,
                schema_version=spec.schema_version,
                sequence=spec.sequence,
                provider_call_id=f"call-{spec.sequence}",
                logical_input_hash=HASH,
                metrics=_metrics(0.8 if spec.variant == "A" else 0.9),
                repair_count=0,
                input_tokens=10,
                output_tokens=5,
                latency_ms=100,
            )
        )
    report = ABReport.from_observations(plan, rows)
    assert len(report.dev_pairs) == 20
    assert report.dev_mean_delta.key_field_f1 == pytest.approx(0.1)
    assert report.dev_mean_delta.unsupported_fact_claim_rate == pytest.approx(-0.1)
    assert report.cost.baseline.calls == report.cost.candidate.calls == 20
    with pytest.raises(ValueError, match="complete pair"):
        ABReport.from_observations(plan, rows[:-1])


def test_stability_report_enforces_same_hash_and_distinct_calls() -> None:
    records = tuple(f"dev-{index}" for index in range(10))
    plan = StabilityPlan(
        experiment_id="stability-1", record_ids=records, frozen_record_ids=FROZEN
    )
    rows = [
        StabilityObservation(
            experiment_id="stability-1",
            record_id=record_id,
            repetition=repetition,
            logical_input_hash=HASH,
            provider_call_id=f"{record_id}-{repetition}",
            provider_call_ids=(f"{record_id}-{repetition}",),
            category="major_contract" if repetition < 3 else "other",
            direction="positive",
            key_fact_hash=HASH,
            importance=float(50 + repetition),
        )
        for record_id in records
        for repetition in range(1, 4)
    ]
    report = StabilityReport.from_observations(plan, rows)
    assert report.category_flip_rate == 1.0
    assert report.direction_flip_rate == 0.0
    assert report.mean_importance_range == 2.0
    with pytest.raises(ValueError, match="logical_input_hash"):
        StabilityReport.from_observations(
            plan, [*rows[:-1], rows[-1].model_copy(update={"logical_input_hash": "b" * 64})]
        )


def test_natural_holdout_is_pending_until_complete_post_freeze_days_reach_20() -> None:
    frozen_at = datetime(2026, 8, 13, tzinfo=UTC)
    day = date(2026, 8, 14)
    plan = NaturalHoldoutPlan(
        plan_id="holdout-1", candidate_frozen_at=frozen_at, trading_days=(day,)
    )
    records = tuple(
        NaturalHoldoutRecord(
            record_id=f"record-{index}",
            trading_day=day,
            source_position=index,
            publish_at=datetime(2026, 8, 14, 1, index, tzinfo=UTC),
            content_sha256=HASH,
        )
        for index in range(1, 21)
    )
    ready = NaturalHoldoutReport.from_records(
        plan,
        records,
        (NaturalHoldoutDay(trading_day=day, complete=True, expected_record_count=20),),
    )
    assert ready.status == "ready"
    pending = NaturalHoldoutReport.from_records(
        plan,
        records[:19],
        (NaturalHoldoutDay(trading_day=day, complete=False, expected_record_count=20),),
    )
    assert pending.status == "pending"


def test_holdout_rejects_overlap_and_non_natural_order() -> None:
    with pytest.raises(ValidationError, match="after freeze"):
        NaturalHoldoutPlan(
            plan_id="bad",
            candidate_frozen_at=datetime(2026, 8, 13, tzinfo=UTC),
            trading_days=(date(2026, 8, 12),),
        )
