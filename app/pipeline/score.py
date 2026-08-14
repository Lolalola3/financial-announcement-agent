"""Deterministic rubric_v1 execution; the model never calculates final scores."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from pydantic import BaseModel

from app.domain.enums import (
    AnnouncementCategory,
    DecisionSource,
    Direction,
    ScoreStatus,
    TargetDimension,
)
from app.domain.extraction import AnalysisOutput, analysis_output_adapter
from app.domain.facts import Fact
from app.domain.payloads import (
    BindingStatus,
    ChangeState,
    CompletionStatus,
    DistributionStage,
    ThresholdCrossing,
)
from app.domain.rubric_proposal import RubricProposalValidation
from app.domain.scoring import (
    CapTrigger,
    ComponentDecision,
    CoverageGroupDecision,
    DirectionDecision,
    QualityComponents,
    ScoreArtifact,
)
from app.rubric import CategoryConfig, RubricConfig

_D = Decimal
_COMPONENT_ORDER = ("materiality", "certainty", "scope", "governance_relevance")


def _leaf_value(payload: BaseModel, path: str) -> Any:
    value: Any = payload
    for part in path.split("."):
        value = getattr(value, part, None)
    return value


def _fact_present(value: Any, allowed_values: tuple[str, ...] | None = None) -> bool:
    if isinstance(value, Fact):
        normalized = value.value_normalized
        if (
            normalized is None
            or not value.evidence
            or not all(item.locatable for item in value.evidence)
        ):
            return False
        if isinstance(normalized, list):
            return bool(value.value_raw and value.evidence)
        scalar = normalized.value if hasattr(normalized, "value") else normalized
        if scalar in {"unknown", "unclear"}:
            return False
        return bool(allowed_values is None or str(scalar) in allowed_values)
    if isinstance(value, BaseModel):
        facts = [item for item in value.__dict__.values() if isinstance(item, Fact)]
        return bool(facts) and all(_fact_present(item) for item in facts)
    return False


def _fact_evidence_ids(value: Any) -> tuple[str, ...]:
    if isinstance(value, Fact):
        return tuple(item.evidence_id for item in value.evidence if item.locatable)
    if isinstance(value, BaseModel):
        result: list[str] = []
        for item in value.__dict__.values():
            result.extend(_fact_evidence_ids(item))
        return tuple(result)
    return ()


def _applicable(payload: BaseModel, rule: Any) -> bool:
    if rule is None:
        return True
    value = _leaf_value(payload, rule.field)
    normalized: Any = value.value_normalized if isinstance(value, Fact) else None
    scalar = normalized.value if hasattr(normalized, "value") else normalized
    if rule.operator == "in":
        return bool(str(scalar) in set(rule.values or ()))
    if rule.operator == "equals":
        return bool(str(scalar) == rule.value)
    if rule.operator == "greater_than":
        return bool(scalar is not None and Decimal(str(scalar)) > Decimal(str(rule.value)))
    return False


def resolve_coverage(
    payload: BaseModel, category: CategoryConfig
) -> tuple[tuple[CoverageGroupDecision, ...], Decimal]:
    decisions: list[CoverageGroupDecision] = []
    achieved_weight = Decimal(0)
    applicable_weight = Decimal(0)
    for group_id, group in category.required_for_score.groups.items():
        applicable = _applicable(payload, group.applicable_when)
        achieved = False
        selected: str | None = None
        fields: tuple[str, ...] = group.fields or ()
        missing: list[str] = []
        if applicable:
            applicable_weight += group.weight
            if group.mode == "all":
                achieved = all(_fact_present(_leaf_value(payload, field)) for field in fields)
            else:
                for alternative in group.alternatives or ():
                    ok = all(
                        _fact_present(
                            _leaf_value(payload, field),
                            alternative.allowed_values if len(alternative.fields) == 1 else None,
                        )
                        for field in alternative.fields
                    )
                    if ok:
                        achieved = True
                        selected = alternative.id
                        fields = alternative.fields
                        break
                if not achieved and group.alternatives:
                    fields = group.alternatives[0].fields
            if achieved:
                achieved_weight += group.weight
            else:
                for field in fields:
                    fact = _leaf_value(payload, field)
                    if isinstance(fact, Fact) and fact.missing_reason is not None:
                        missing.append(f"{field}:{fact.missing_reason.value}")
                    elif not _fact_present(fact):
                        missing.append(f"{field}:not_counted")
        decisions.append(
            CoverageGroupDecision(
                group_id=group_id,
                weight=group.weight,
                applicable=applicable,
                applicability_rule_id=(
                    f"coverage_v1.{group_id}.applicable_when" if group.applicable_when else None
                ),
                selected_alternative=selected,
                field_paths=tuple(f"/payload/{field.replace('.', '/')}" for field in fields),
                achieved=achieved,
                missing_reasons=tuple(missing),
            )
        )
    coverage = achieved_weight / applicable_weight if applicable_weight else Decimal(0)
    return tuple(decisions), coverage


def _decimal_fact(payload: BaseModel, name: str) -> Decimal | None:
    fact = _leaf_value(payload, name)
    if isinstance(fact, Fact) and fact.value_normalized is not None:
        return Decimal(str(fact.value_normalized))
    return None


def _enum_fact(payload: BaseModel, name: str) -> str | None:
    fact = _leaf_value(payload, name)
    if not isinstance(fact, Fact) or fact.value_normalized is None:
        return None
    return str(getattr(fact.value_normalized, "value", fact.value_normalized))


def _bin(value: Decimal, thresholds: tuple[Decimal, ...]) -> int:
    scores = (0, 25, 50, 75, 100)
    return scores[sum(value >= threshold for threshold in thresholds)]


def _component_scores(
    category: AnnouncementCategory, payload: BaseModel
) -> dict[str, tuple[int, str, tuple[str, ...]]]:
    materiality = 0
    certainty = 0
    governance = 0
    material_fields: tuple[str, ...] = ()
    certainty_fields: tuple[str, ...] = ()
    governance_fields: tuple[str, ...] = ()
    if category == AnnouncementCategory.EARNINGS_FORECAST:
        governance_fields = ("accounting_status",)
        state = _enum_fact(payload, "change_state")
        lower, upper = _decimal_fact(payload, "yoy_lower"), _decimal_fact(payload, "yoy_upper")
        if state in {
            ChangeState.TURN_TO_PROFIT.value,
            ChangeState.TURN_TO_LOSS.value,
            ChangeState.FIRST_LOSS.value,
        }:
            materiality = 100
            material_fields = ("change_state",)
        elif lower is not None or upper is not None:
            magnitude = max(abs(value) for value in (lower, upper) if value is not None)
            materiality = _bin(magnitude, (_D("0.10"), _D("0.30"), _D("0.50"), _D("1.00")))
            material_fields = ("yoy_lower", "yoy_upper")
        status = _enum_fact(payload, "accounting_status")
        certainty = 75 if status == "audited" else (50 if status else 0)
        certainty_fields = ("accounting_status", "forecast_lower", "forecast_upper")
        governance = 25 if status else 0
    elif category == AnnouncementCategory.MAJOR_CONTRACT:
        ratio = _decimal_fact(payload, "revenue_ratio")
        amount = _decimal_fact(payload, "amount")
        currency = _enum_fact(payload, "currency")
        if ratio is not None:
            materiality = _bin(ratio, (_D("0.05"), _D("0.10"), _D("0.20"), _D("0.50")))
            material_fields = ("revenue_ratio",)
        elif amount is not None and currency == "CNY":
            materiality = min(
                75,
                _bin(
                    amount,
                    (
                        _D("10000000"),
                        _D("50000000"),
                        _D("200000000"),
                        _D("999999999999999"),
                    ),
                ),
            )
            material_fields = ("amount", "currency")
        binding = _enum_fact(payload, "binding_status")
        certainty = {
            BindingStatus.INTENTION.value: 0,
            BindingStatus.FRAMEWORK.value: 25,
            BindingStatus.SIGNED_PENDING.value: 50,
            BindingStatus.CONDITIONALLY_EFFECTIVE.value: 50,
            BindingStatus.EFFECTIVE.value: 75,
            BindingStatus.IN_PERFORMANCE.value: 75,
            BindingStatus.COMPLETED.value: 100,
        }.get(binding or "", 0)
        certainty_fields = ("binding_status", "effective_conditions")
        related = _enum_fact(payload, "related_party")
        governance = 75 if related == "yes" else (25 if related == "no" else 0)
        governance_fields = ("related_party",)
    elif category == AnnouncementCategory.DIVIDEND_DISTRIBUTION:
        governance_fields = ("stage",)
        cash = _decimal_fact(payload, "cash_per_10")
        if cash is not None:
            materiality = _bin(cash, (_D("0.5"), _D("2"), _D("5"), _D("10")))
            material_fields = ("cash_per_10",)
        else:
            bonus = _decimal_fact(payload, "bonus_per_10")
            conversion = _decimal_fact(payload, "conversion_per_10")
            if bonus is not None:
                materiality = _bin(bonus, (_D("0.5"), _D("2"), _D("5"), _D("10")))
                material_fields = ("bonus_per_10",)
            elif conversion is not None:
                materiality = _bin(conversion, (_D("0.5"), _D("2"), _D("5"), _D("10")))
                material_fields = ("conversion_per_10",)
        stage = _enum_fact(payload, "stage")
        certainty = {
            DistributionStage.PROPOSAL.value: 25,
            DistributionStage.BOARD_APPROVED.value: 25,
            DistributionStage.SHAREHOLDER_APPROVED.value: 50,
            DistributionStage.IMPLEMENTATION_ANNOUNCED.value: 75,
            DistributionStage.COMPLETED.value: 100,
            DistributionStage.CANCELLED.value: 100,
        }.get(stage or "", 0)
        certainty_fields = ("stage",)
        governance = 25 if stage else 0
    elif category == AnnouncementCategory.OWNERSHIP_CHANGE:
        change = _decimal_fact(payload, "change_ratio")
        before = _decimal_fact(payload, "ratio_before")
        after = _decimal_fact(payload, "ratio_after")
        ownership_magnitude: Decimal | None = change
        if ownership_magnitude is None and before is not None and after is not None:
            ownership_magnitude = abs(after - before)
        if ownership_magnitude is not None:
            percentage_points = abs(ownership_magnitude) * 100
            materiality = _bin(percentage_points, (_D("0.5"), _D("1"), _D("3"), _D("5")))
            material_fields = (
                ("change_ratio",) if change is not None else ("ratio_before", "ratio_after")
            )
        completion = _enum_fact(payload, "completion_status")
        certainty = {
            CompletionStatus.PLANNED.value: 25,
            CompletionStatus.IN_PROGRESS.value: 50,
            CompletionStatus.COMPLETED.value: 75,
            CompletionStatus.TERMINATED.value: 75,
        }.get(completion or "", 0)
        certainty_fields = ("completion_status",)
        threshold = _enum_fact(payload, "threshold_crossing")
        governance = {
            ThresholdCrossing.NONE.value: 25,
            ThresholdCrossing.CROSSES_5_PERCENT.value: 75,
            ThresholdCrossing.CONTROL_CHANGE_POSSIBLE.value: 100,
        }.get(threshold or "", 0)
        governance_fields = ("threshold_crossing",)
    return {
        "materiality": (materiality, "materiality_v1", material_fields),
        "certainty": (certainty, "certainty_v1", certainty_fields),
        "scope": _scope_score(category, payload),
        "governance_relevance": (governance, "governance_v1", governance_fields),
    }


def _scope_score(
    category: AnnouncementCategory, payload: BaseModel
) -> tuple[int, str, tuple[str, ...]]:
    rules: dict[AnnouncementCategory, tuple[str, ...]] = {
        AnnouncementCategory.EARNINGS_FORECAST: ("period",),
        AnnouncementCategory.MAJOR_CONTRACT: ("term",),
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: ("base_shares",),
        AnnouncementCategory.OWNERSHIP_CHANGE: ("holder_role",),
    }
    fields = rules[category]
    if not all(_fact_present(_leaf_value(payload, field)) for field in fields):
        return (0, f"{category.value}.scope_missing_v1", fields)
    # Conservative anchor 50 is only emitted with the issuer-level scope fact cited.
    return (50, f"{category.value}.issuer_level_scope_v1", fields)


def _target(category: AnnouncementCategory) -> TargetDimension:
    return {
        AnnouncementCategory.EARNINGS_FORECAST: TargetDimension.EARNINGS,
        AnnouncementCategory.MAJOR_CONTRACT: TargetDimension.ORDERS,
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: TargetDimension.SHAREHOLDER_RETURN,
        AnnouncementCategory.OWNERSHIP_CHANGE: TargetDimension.OWNERSHIP_RISK,
    }[category]


def score_analysis(
    analysis: AnalysisOutput,
    rubric: RubricConfig,
    *,
    text_quality: Decimal = Decimal(1),
    page_coverage: Decimal = Decimal(1),
    rubric_proposal: RubricProposalValidation | None = None,
) -> ScoreArtifact:
    category = AnnouncementCategory(analysis.predicted_category)
    if (
        category
        not in {
            AnnouncementCategory.EARNINGS_FORECAST,
            AnnouncementCategory.MAJOR_CONTRACT,
            AnnouncementCategory.DIVIDEND_DISTRIBUTION,
            AnnouncementCategory.OWNERSHIP_CHANGE,
        }
        or analysis.payload is None
    ):
        raise ValueError("other/ambiguous analyses are not scoreable")
    payload = cast(BaseModel, analysis.payload)
    category_config = rubric.categories[category.value]
    coverage_decisions, coverage = resolve_coverage(payload, category_config)
    component_inputs = _component_scores(category, payload)
    semantic_components: dict[str, Any] = {
        item.component: item
        for item in (
            rubric_proposal.formally_adoptable_components
            if rubric_proposal is not None and rubric_proposal.accepted
            else ()
        )
    }
    component_decisions: list[ComponentDecision] = []
    for component in _COMPONENT_ORDER:
        score, rule_id, fields = component_inputs[component]
        semantic = semantic_components.get(component)
        if semantic is not None:
            score = int(semantic.anchor_id)
            rule_id = "rubric_proposal_v1.validated_anchor"
            fields = tuple(
                path.removeprefix("/payload/").replace("/", ".")
                for path in semantic.supporting_field_paths
            )
        evidence_ids: list[str] = []
        for field in fields:
            evidence_ids.extend(_fact_evidence_ids(_leaf_value(payload, field)))
        component_decisions.append(
            ComponentDecision(
                component=cast(Any, component),
                score=cast(Any, score),
                anchor_id=str(score),
                yaml_path=f"/categories/{category.value}/components/{component}/anchors/{score}",
                decision_source=(
                    DecisionSource.LLM_SEMANTIC_WITH_EVIDENCE
                    if semantic is not None
                    else DecisionSource.CODE_RULE
                ),
                rule_id=rule_id,
                supporting_field_paths=tuple(f"/payload/{field}" for field in fields),
                supporting_evidence_ids=tuple(dict.fromkeys(evidence_ids)),
                rationale=(
                    semantic.rationale
                    if semantic is not None
                    else "deterministic rubric_v1 rule"
                ),
                rule_inputs={
                    "category": category.value,
                    "proposal_validated": semantic is not None,
                },
            )
        )
    present_groups = [item for item in coverage_decisions if item.applicable and item.achieved]
    locatable = Decimal(1) if present_groups else Decimal(0)
    schema_business = (
        Decimal(1)
        if (analysis.validation.schema_valid and analysis.validation.business_rules_valid)
        else Decimal(0)
    )
    consistency = Decimal(1) if not analysis.announcement.conflict_flags else Decimal("0.5")
    quality_components = QualityComponents(
        evidence_locatability=locatable,
        schema_business_validation=schema_business,
        text_quality=text_quality,
        cross_field_consistency=consistency,
        relevant_page_coverage=page_coverage,
        inputs={"applicable_groups": sum(item.applicable for item in coverage_decisions)},
    )
    raw_quality = sum(
        (
            getattr(quality_components, name) * weight
            for name, weight in rubric.quality.formula.items()
        ),
        Decimal(0),
    )
    caps: list[CapTrigger] = []
    error_codes = set(analysis.validation.error_codes)
    for cap_id, cap in rubric.quality.hard_caps.items():
        matched = tuple(code for code in cap.trigger_error_codes if code in error_codes)
        if matched:
            caps.append(
                CapTrigger(
                    cap_id=cap_id,
                    cap=cap.cap,
                    action=ScoreStatus(cap.action),
                    error_codes=matched,
                )
            )
    final_quality = min([raw_quality, *(item.cap for item in caps)])
    actions = {item.action for item in caps}
    if "REPAIR_EXHAUSTED" in error_codes:
        actions.add(ScoreStatus.MANUAL_REVIEW)
    if not (
        analysis.validation.schema_valid
        and analysis.validation.business_rules_valid
        and analysis.validation.evidence_valid
    ):
        actions.add(ScoreStatus.MANUAL_REVIEW)
    if coverage < rubric.coverage.minimum_for_score:
        actions.add(ScoreStatus.INSUFFICIENT_DATA)
    if final_quality < rubric.quality.manual_review_threshold and not actions:
        actions.add(ScoreStatus.MANUAL_REVIEW)
    precedence = [ScoreStatus(item) for item in rubric.quality.action_precedence]
    status = next((item for item in precedence if item in actions), ScoreStatus.ELIGIBLE)
    importance: Decimal | None = None
    impact_strength: int | None = None
    if status == ScoreStatus.ELIGIBLE:
        score_by_name = {item.component: Decimal(item.score) for item in component_decisions}
        importance = sum(
            (
                score_by_name[cast(Any, name)] * weight
                for name, weight in rubric.scoring.importance_formula.items()
            ),
            Decimal(0),
        )
        materiality = score_by_name["materiality"]
        impact_strength = rubric.scoring.impact_strength_rule.mapping[str(materiality)]
    semantic_direction = (
        rubric_proposal.formally_adoptable_direction
        if rubric_proposal is not None and rubric_proposal.accepted
        else None
    )
    direction = (
        semantic_direction.direction if semantic_direction is not None else Direction.UNCERTAIN
    )
    direction_decision = DirectionDecision(
        direction=direction,
        target_dimension=_target(category),
        decision_source=(
            DecisionSource.LLM_SEMANTIC_WITH_EVIDENCE
            if semantic_direction is not None
            else DecisionSource.CODE_RULE
        ),
        rule_id=(
            "rubric_proposal_v1.validated_direction"
            if semantic_direction is not None
            else f"{category.value}.conservative_direction_v1"
        ),
        supporting_field_paths=(
            semantic_direction.supporting_field_paths
            if semantic_direction is not None
            else ("/predicted_category",)
        ),
        supporting_evidence_ids=(
            semantic_direction.supporting_evidence_ids
            if semantic_direction is not None
            else tuple(evidence.evidence_id for evidence in analysis.category_evidence)
        ),
        rationale=(
            semantic_direction.rationale
            if semantic_direction is not None
            else "category action alone does not determine positive or negative direction"
        ),
    )
    trace = {
        "analysis_id": analysis.analysis_id,
        "coverage": str(coverage),
        "components": [item.model_dump(mode="json") for item in component_decisions],
        "quality": quality_components.model_dump(mode="json"),
        "caps": [item.model_dump(mode="json") for item in caps],
        "status": status.value,
    }
    trace_hash = hashlib.sha256(
        json.dumps(trace, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return ScoreArtifact(
        score_artifact_id=str(uuid4()),
        analysis_id=analysis.analysis_id,
        component_decisions=cast(Any, tuple(component_decisions)),
        coverage_decisions=coverage_decisions,
        score_coverage=coverage,
        quality_components=quality_components,
        raw_quality_score=raw_quality,
        cap_triggers=tuple(caps),
        final_quality_score=final_quality,
        score_status=status,
        importance=importance,
        direction_decision=direction_decision,
        impact_strength=impact_strength,
        calculation_trace_hash=trace_hash,
    )


def align_analysis_validation(analysis: AnalysisOutput, score: ScoreArtifact) -> AnalysisOutput:
    """Copy executable score gates back to ValidationResult without changing facts."""

    raw = analysis.model_dump(mode="json")
    raw["validation"] = analysis.validation.model_copy(
        update={
            "score_coverage": score.score_coverage,
            "quality_score": (
                score.final_quality_score
                if analysis.validation.evidence_valid
                else Decimal(0)
            ),
            "score_status": score.score_status,
        }
    ).model_dump(mode="json")
    return analysis_output_adapter.validate_python(raw)
