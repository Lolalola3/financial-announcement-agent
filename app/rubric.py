"""Strong loader and executable structural validation for rubric_v1."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

COMPONENTS = {"materiality", "certainty", "scope", "governance_relevance"}
CATEGORIES = {
    "earnings_forecast",
    "major_contract",
    "dividend_distribution",
    "ownership_change",
}
QUALITY_COMPONENTS = {
    "evidence_locatability",
    "schema_business_validation",
    "text_quality",
    "cross_field_consistency",
    "relevant_page_coverage",
}
ALLOWED_SCORES = {0, 25, 50, 75, 100}

PAYLOAD_FIELDS: dict[str, set[str]] = {
    "earnings_forecast": {
        "period",
        "primary_metric",
        "forecast_lower",
        "forecast_upper",
        "currency_unit",
        "yoy_lower",
        "yoy_upper",
        "change_state",
        "change_reason",
        "accounting_status",
        "prior_period_value",
        "small_base_guard_reason",
    },
    "major_contract": {
        "issuer_role",
        "counterparty",
        "subject",
        "amount",
        "currency",
        "revenue_ratio",
        "binding_status",
        "effective_conditions",
        "term",
        "related_party",
        "performance_uncertainty",
        "materiality_basis",
        "contract_scope",
    },
    "dividend_distribution": {
        "record_year",
        "base_shares",
        "cash_per_10",
        "bonus_per_10",
        "conversion_per_10",
        "stage",
        "key_dates",
        "tax_note",
        "distribution_scope",
    },
    "ownership_change": {
        "holder",
        "holder_role",
        "action",
        "shares",
        "ratio_before",
        "ratio_after",
        "change_ratio",
        "method",
        "price_or_range",
        "completion_status",
        "threshold_crossing",
        "purpose_or_reason",
    },
}


class ApplicabilityRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    operator: Literal["in", "equals", "greater_than"]
    values: tuple[str, ...] | None = None
    value: str | None = None


class CoverageAlternative(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    id: str
    fields: tuple[str, ...] = Field(min_length=1)
    allowed_values: tuple[str, ...] | None = None


class CoverageGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    weight: Decimal = Field(gt=0, le=1)
    mode: Literal["all", "one_of"]
    fields: tuple[str, ...] | None = None
    alternatives: tuple[CoverageAlternative, ...] | None = None
    applicable_when: ApplicabilityRule | None = None

    @model_validator(mode="after")
    def mode_shape(self) -> CoverageGroup:
        if self.mode == "all" and (not self.fields or self.alternatives is not None):
            raise ValueError("all group requires fields and forbids alternatives")
        if self.mode == "one_of" and (not self.alternatives or self.fields is not None):
            raise ValueError("one_of group requires alternatives and forbids fields")
        return self


class RequiredForScore(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    group_weights_sum: Decimal
    critical_group_ids: tuple[str, ...]
    groups: dict[str, CoverageGroup]


class ComponentConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    anchors: dict[str, str]


class CategoryConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    label: str
    depth: Literal["deep", "narrow"]
    target_dimension: str
    required_for_score: RequiredForScore
    components: dict[str, ComponentConfig]


class HardCapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cap: Decimal = Field(ge=0, le=1)
    score_allowed: bool
    action: Literal["terminal_failed", "manual_review", "insufficient_data", "eligible"]
    trigger_error_codes: tuple[str, ...] = Field(min_length=1)


class QualityConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    version: str
    formula: dict[str, Decimal]
    manual_review_threshold: Decimal
    components: dict[str, dict[str, Any]]
    calculation_order: tuple[str, ...]
    action_precedence: tuple[str, ...]
    hard_caps: dict[str, HardCapConfig]


class ImpactStrengthRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_component: Literal["materiality"]
    mapping: dict[str, int]
    direction_independent: bool
    emit_only_when_score_status: Literal["eligible"]


class ScoringConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    allowed_component_scores: tuple[int, ...]
    importance_formula: dict[str, Decimal]
    impact_strength_rule: ImpactStrengthRule
    minimum_score_coverage: Decimal


class CoverageConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    version: str
    minimum_for_score: Decimal
    group_modes: dict[str, str]
    missing_reason_values: tuple[str, ...]


class RubricConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    version: Literal["rubric_v1"]
    status: str
    scoring: ScoringConfig
    quality: QualityConfig
    coverage: CoverageConfig
    categories: dict[str, CategoryConfig]

    @model_validator(mode="after")
    def executable_contract_is_complete(self) -> RubricConfig:
        if set(self.scoring.allowed_component_scores) != ALLOWED_SCORES:
            raise ValueError("allowed component scores must be exactly 0/25/50/75/100")
        if set(self.scoring.importance_formula) != COMPONENTS:
            raise ValueError("importance formula must define all four components")
        if sum(self.scoring.importance_formula.values(), Decimal(0)) != Decimal(1):
            raise ValueError("importance weights must sum to 1")
        if set(self.quality.formula) != QUALITY_COMPONENTS:
            raise ValueError("quality formula must define exactly five components")
        if sum(self.quality.formula.values(), Decimal(0)) != Decimal(1):
            raise ValueError("quality weights must sum to 1")
        if set(self.quality.components) != QUALITY_COMPONENTS:
            raise ValueError("quality component calculation contracts are incomplete")
        expected_order = (
            "validate_schema_business_rules_and_evidence",
            "resolve_group_applicability_and_score_coverage",
            "calculate_raw_quality_components_and_weighted_sum",
            "apply_all_matching_hard_caps_using_minimum_cap",
            "resolve_action_by_precedence",
            "emit_importance_only_if_all_score_gates_pass",
        )
        if self.quality.calculation_order != expected_order:
            raise ValueError("quality calculation order differs from the frozen contract")
        if self.quality.action_precedence != (
            "terminal_failed",
            "manual_review",
            "insufficient_data",
            "eligible",
        ):
            raise ValueError("action precedence differs from the frozen contract")
        if set(self.categories) != CATEGORIES:
            raise ValueError("rubric must contain exactly the four MVP categories")
        expected_mapping = {
            str(score): index + 1 for index, score in enumerate(sorted(ALLOWED_SCORES))
        }
        if self.scoring.impact_strength_rule.mapping != expected_mapping:
            raise ValueError("impact strength mapping is incomplete")
        if self.coverage.minimum_for_score != self.scoring.minimum_score_coverage:
            raise ValueError("coverage thresholds disagree")
        for category_name, category in self.categories.items():
            self._validate_category(category_name, category)
        return self

    @staticmethod
    def _validate_category(category_name: str, category: CategoryConfig) -> None:
        if set(category.components) != COMPONENTS:
            raise ValueError(f"{category_name} does not define all four components")
        expected_anchor_keys = {str(score) for score in ALLOWED_SCORES}
        for component_name, component in category.components.items():
            if set(component.anchors) != expected_anchor_keys:
                raise ValueError(f"{category_name}.{component_name} anchors are incomplete")
        groups = category.required_for_score.groups
        actual_sum = sum((group.weight for group in groups.values()), Decimal(0))
        if actual_sum != Decimal(1) or category.required_for_score.group_weights_sum != Decimal(1):
            raise ValueError(f"{category_name} coverage weights must sum to 1")
        unknown_critical = set(category.required_for_score.critical_group_ids) - set(groups)
        if unknown_critical:
            raise ValueError(f"{category_name} has unknown critical groups: {unknown_critical}")
        valid_fields = PAYLOAD_FIELDS[category_name]
        for group_id, group in groups.items():
            field_sets = (
                [group.fields]
                if group.fields is not None
                else [alternative.fields for alternative in group.alternatives or ()]
            )
            for fields in field_sets:
                unknown = set(fields or ()) - valid_fields
                if unknown:
                    raise ValueError(f"{category_name}.{group_id} uses unknown fields: {unknown}")
            if group.applicable_when and group.applicable_when.field not in valid_fields:
                raise ValueError(f"{category_name}.{group_id} applicability field is unknown")


def load_rubric(path: Path) -> RubricConfig:
    """Load YAML without mutation and validate all executable invariants."""

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if not isinstance(raw, dict):
        raise ValueError("rubric root must be a mapping")
    return RubricConfig.model_validate(raw)
