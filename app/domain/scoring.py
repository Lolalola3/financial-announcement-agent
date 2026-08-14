"""Independent deterministic scoring artifact contract."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import DecisionSource, Direction, ScoreStatus, TargetDimension

ComponentName = Literal["materiality", "certainty", "scope", "governance_relevance"]
AllowedScore = Literal[0, 25, 50, 75, 100]


class ComponentDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    component: ComponentName
    score: AllowedScore
    anchor_id: str
    yaml_path: str
    decision_source: DecisionSource
    rule_id: str
    supporting_field_paths: tuple[str, ...]
    supporting_evidence_ids: tuple[str, ...]
    rationale: str
    rule_inputs: dict[str, str | int | bool | None]


class CoverageGroupDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    group_id: str
    weight: Decimal = Field(gt=0, le=1)
    applicable: bool
    applicability_rule_id: str | None = None
    selected_alternative: str | None = None
    field_paths: tuple[str, ...]
    achieved: bool
    missing_reasons: tuple[str, ...] = ()


class QualityComponents(BaseModel):
    model_config = ConfigDict(frozen=True)

    evidence_locatability: Decimal = Field(ge=0, le=1)
    schema_business_validation: Decimal = Field(ge=0, le=1)
    text_quality: Decimal = Field(ge=0, le=1)
    cross_field_consistency: Decimal = Field(ge=0, le=1)
    relevant_page_coverage: Decimal = Field(ge=0, le=1)
    inputs: dict[str, str | int | Decimal | bool]


class CapTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    cap_id: str
    cap: Decimal = Field(ge=0, le=1)
    action: ScoreStatus
    error_codes: tuple[str, ...]
    supporting_evidence_ids: tuple[str, ...] = ()


class DirectionDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    direction: Direction
    target_dimension: TargetDimension
    decision_source: DecisionSource
    rule_id: str
    supporting_field_paths: tuple[str, ...]
    supporting_evidence_ids: tuple[str, ...]
    rationale: str


class ScoreArtifact(BaseModel):
    model_config = ConfigDict(frozen=True)

    score_artifact_id: str
    analysis_id: str
    rubric_version: Literal["rubric_v1"] = "rubric_v1"
    component_decisions: tuple[
        ComponentDecision,
        ComponentDecision,
        ComponentDecision,
        ComponentDecision,
    ]
    coverage_decisions: tuple[CoverageGroupDecision, ...]
    score_coverage: Decimal = Field(ge=0, le=1)
    quality_components: QualityComponents
    raw_quality_score: Decimal = Field(ge=0, le=1)
    cap_triggers: tuple[CapTrigger, ...] = ()
    final_quality_score: Decimal = Field(ge=0, le=1)
    score_status: ScoreStatus
    importance: Decimal | None = Field(default=None, ge=0, le=100)
    direction_decision: DirectionDecision
    impact_strength: int | None = Field(default=None, ge=1, le=5)
    calculation_trace_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def enforce_component_set_and_gates(self) -> ScoreArtifact:
        names = [decision.component for decision in self.component_decisions]
        expected = {"materiality", "certainty", "scope", "governance_relevance"}
        if set(names) != expected or len(names) != len(set(names)):
            raise ValueError("component_decisions must contain each component exactly once")
        if self.score_status == ScoreStatus.ELIGIBLE:
            if self.importance is None or self.impact_strength is None:
                raise ValueError("eligible scores require importance and impact_strength")
        elif self.importance is not None or self.impact_strength is not None:
            raise ValueError("ineligible scores cannot emit importance or impact_strength")
        return self
