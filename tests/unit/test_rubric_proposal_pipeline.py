from __future__ import annotations

from app.config import PROJECT_ROOT
from app.domain.enums import DecisionSource
from app.pipeline.score import score_analysis
from app.rubric import load_rubric
from tests.unit.test_rubric_proposal import _analysis, _proposal, _validate


def test_validated_proposal_can_only_replace_whitelisted_semantic_decisions() -> None:
    analysis = _analysis()
    proposal = _proposal()
    proposal["component_proposals"][2]["anchor_id"] = "75"
    proposal["component_proposals"][3]["anchor_id"] = "50"
    proposal["direction_proposal"]["direction"] = "positive"
    validation = _validate(proposal)
    rubric = load_rubric(PROJECT_ROOT / "config" / "rubric_v1.yaml")

    baseline = score_analysis(analysis, rubric)
    scored = score_analysis(analysis, rubric, rubric_proposal=validation)
    baseline_by_name = {item.component: item for item in baseline.component_decisions}
    scored_by_name = {item.component: item for item in scored.component_decisions}

    for name in ("materiality", "certainty"):
        assert scored_by_name[name].score == baseline_by_name[name].score
        assert scored_by_name[name].decision_source == DecisionSource.CODE_RULE
    assert scored_by_name["scope"].score == 75
    assert scored_by_name["governance_relevance"].score == 50
    assert scored_by_name["scope"].decision_source == DecisionSource.LLM_SEMANTIC_WITH_EVIDENCE
    assert scored.direction_decision.direction.value == "positive"
    assert scored.direction_decision.decision_source == DecisionSource.LLM_SEMANTIC_WITH_EVIDENCE
    assert scored.importance is not None


def test_rejected_proposal_is_not_applied() -> None:
    analysis = _analysis()
    invalid = _proposal()
    invalid["component_proposals"][0]["importance"] = 100
    validation = _validate(invalid)
    rubric = load_rubric(PROJECT_ROOT / "config" / "rubric_v1.yaml")

    baseline = score_analysis(analysis, rubric)
    scored = score_analysis(analysis, rubric, rubric_proposal=validation)

    assert validation.accepted is False
    assert [item.score for item in scored.component_decisions] == [
        item.score for item in baseline.component_decisions
    ]
    assert scored.direction_decision.direction == baseline.direction_decision.direction
