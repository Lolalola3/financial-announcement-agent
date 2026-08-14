from __future__ import annotations

from app.config import PROJECT_ROOT
from app.domain.enums import AnnouncementCategory
from app.pipeline.score import _component_scores
from app.rubric import load_rubric
from tests.unit.test_domain_models import _dividend_payload, _earnings_payload


def test_scope_decision_cites_category_fact_instead_of_unconditional_middle_score() -> None:
    rubric = load_rubric(PROJECT_ROOT / "config" / "rubric_v1.yaml")
    assert rubric.status == "implemented_offline_live_unvalidated"
    score, rule, fields = _component_scores(
        AnnouncementCategory.EARNINGS_FORECAST, _earnings_payload()
    )["scope"]
    assert score == 50
    assert fields == ("period",)
    assert "issuer_level_scope" in rule


def test_missing_cash_does_not_become_zero_when_bonus_is_present() -> None:
    payload = _dividend_payload().model_dump(mode="json")
    payload["cash_per_10"] = {
        "value_raw": None,
        "value_normalized": None,
        "unit": "CNY_per_10_shares",
        "evidence": [],
        "missing_reason": "source_missing",
        "normalization_notes": [],
    }
    payload["bonus_per_10"]["value_normalized"] = "5"
    payload["bonus_per_10"]["value_raw"] = "5"
    from app.domain.payloads import DividendDistributionPayload

    materiality = _component_scores(
        AnnouncementCategory.DIVIDEND_DISTRIBUTION,
        DividendDistributionPayload.model_validate(payload),
    )["materiality"]
    assert materiality[0] == 75
    assert materiality[2] == ("bonus_per_10",)
