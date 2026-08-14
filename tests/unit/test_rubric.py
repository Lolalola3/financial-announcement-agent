from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.rubric import load_rubric

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUBRIC_PATH = PROJECT_ROOT / "config" / "rubric_v1.yaml"
ALLOWED_SCORES = {0, 25, 50, 75, 100}
CATEGORIES = {
    "earnings_forecast",
    "major_contract",
    "dividend_distribution",
    "ownership_change",
}
COMPONENTS = {"materiality", "certainty", "scope", "governance_relevance"}
QUALITY_COMPONENTS = {
    "evidence_locatability",
    "schema_business_validation",
    "text_quality",
    "cross_field_consistency",
    "relevant_page_coverage",
}


def test_frozen_rubric_is_complete_and_executable() -> None:
    rubric = load_rubric(RUBRIC_PATH)

    assert set(rubric.categories) == CATEGORIES
    assert set(rubric.scoring.allowed_component_scores) == ALLOWED_SCORES
    assert set(rubric.scoring.importance_formula) == COMPONENTS
    assert sum(rubric.scoring.importance_formula.values(), Decimal(0)) == Decimal(1)
    assert rubric.coverage.minimum_for_score == Decimal("0.80")
    assert rubric.coverage.minimum_for_score == rubric.scoring.minimum_score_coverage

    expected_anchors = {str(score) for score in ALLOWED_SCORES}
    for category in rubric.categories.values():
        assert set(category.components) == COMPONENTS
        assert sum(
            (group.weight for group in category.required_for_score.groups.values()), Decimal(0)
        ) == Decimal(1)
        assert set(category.required_for_score.critical_group_ids) <= set(
            category.required_for_score.groups
        )
        assert any(group.mode == "one_of" for group in category.required_for_score.groups.values())
        for component in category.components.values():
            assert set(component.anchors) == expected_anchors


def test_quality_formula_caps_and_action_order_are_frozen() -> None:
    rubric = load_rubric(RUBRIC_PATH)

    assert set(rubric.quality.formula) == QUALITY_COMPONENTS
    assert sum(rubric.quality.formula.values(), Decimal(0)) == Decimal(1)
    assert rubric.quality.action_precedence == (
        "terminal_failed",
        "manual_review",
        "insufficient_data",
        "eligible",
    )
    assert rubric.quality.hard_caps["critical_evidence_not_locatable"].cap == Decimal(0)
    assert not rubric.quality.hard_caps["critical_evidence_not_locatable"].score_allowed
    assert rubric.quality.hard_caps["parser_terminal_failure"].action == "terminal_failed"


def test_impact_strength_is_derived_only_from_materiality_bins() -> None:
    rubric = load_rubric(RUBRIC_PATH)

    rule = rubric.scoring.impact_strength_rule
    assert rule.source_component == "materiality"
    assert rule.mapping == {"0": 1, "25": 2, "50": 3, "75": 4, "100": 5}
    assert rule.direction_independent is True
    assert rule.emit_only_when_score_status == "eligible"


def test_loader_rejects_an_incomplete_category_anchor_set(tmp_path: Path) -> None:
    raw = yaml.safe_load(RUBRIC_PATH.read_text(encoding="utf-8"))
    del raw["categories"]["earnings_forecast"]["components"]["materiality"]["anchors"]["100"]
    invalid_path = tmp_path / "rubric_invalid.yaml"
    invalid_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ValidationError, match="anchors are incomplete"):
        load_rubric(invalid_path)


def test_loader_rejects_coverage_weights_that_do_not_sum_to_one(tmp_path: Path) -> None:
    raw = yaml.safe_load(RUBRIC_PATH.read_text(encoding="utf-8"))
    raw["categories"]["major_contract"]["required_for_score"]["groups"]["term"]["weight"] = 0.11
    invalid_path = tmp_path / "rubric_invalid.yaml"
    invalid_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ValidationError, match="coverage weights must sum to 1"):
        load_rubric(invalid_path)
