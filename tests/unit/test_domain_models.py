from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.domain.enums import (
    AnnouncementCategory,
    DecisionSource,
    Direction,
    ExtractionMethod,
    MissingReason,
    ScoreStatus,
    TargetDimension,
)
from app.domain.extraction import (
    DividendDistributionAnalysis,
    EarningsForecastAnalysis,
    MajorContractAnalysis,
    OwnershipChangeAnalysis,
    ValidationResult,
    analysis_output_adapter,
)
from app.domain.facts import Evidence, Fact
from app.domain.payloads import (
    DividendDistributionPayload,
    EarningsForecastPayload,
    KeyDates,
    MajorContractPayload,
    OwnershipChangePayload,
    PriceRange,
)
from app.domain.scoring import DirectionDecision, QualityComponents, ScoreArtifact

SHA256 = "a" * 64


def _evidence(field_path: str, *, locatable: bool = True) -> Evidence:
    return Evidence(
        evidence_id=f"evidence-{field_path.replace('/', '-')}",
        field_path=field_path,
        page=1,
        evidence_text="公告原文中的最短充分证据",
        bbox=None,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash=SHA256,
        locatable=locatable,
    )


def _present(value: Any, field_path: str, *, unit: str | None = None) -> dict[str, Any]:
    return {
        "value_raw": str(value),
        "value_normalized": value,
        "unit": unit,
        "evidence": [_evidence(field_path).model_dump(mode="json")],
        "missing_reason": None,
        "normalization_notes": [],
    }


def _missing(*, unit: str | None = None) -> dict[str, Any]:
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": unit,
        "evidence": [],
        "missing_reason": MissingReason.SOURCE_MISSING,
        "normalization_notes": [],
    }


def _earnings_payload(
    *, forecast_lower: Decimal = Decimal("100"), forecast_upper: Decimal = Decimal("200")
) -> EarningsForecastPayload:
    return EarningsForecastPayload.model_validate(
        {
            "period": _present("2025-H1", "/payload/period"),
            "primary_metric": _present("attributable_net_profit", "/payload/primary_metric"),
            "forecast_lower": _present(forecast_lower, "/payload/forecast_lower", unit="CNY_yuan"),
            "forecast_upper": _present(forecast_upper, "/payload/forecast_upper", unit="CNY_yuan"),
            "currency_unit": _present("CNY", "/payload/currency_unit"),
            "yoy_lower": _present(Decimal("0.20"), "/payload/yoy_lower", unit="ratio"),
            "yoy_upper": _present(Decimal("0.30"), "/payload/yoy_upper", unit="ratio"),
            "change_state": _present("increase", "/payload/change_state"),
            "change_reason": _present("主营业务改善", "/payload/change_reason"),
            "accounting_status": _present("unaudited", "/payload/accounting_status"),
            "prior_period_value": _missing(unit="CNY_yuan"),
            "small_base_guard_reason": None,
        }
    )


def _major_contract_payload() -> MajorContractPayload:
    return MajorContractPayload.model_validate(
        {
            "issuer_role": _present("seller", "/payload/issuer_role"),
            "counterparty": _present("示例客户", "/payload/counterparty"),
            "subject": _present("设备供应", "/payload/subject"),
            "amount": _present(Decimal("50000000"), "/payload/amount", unit="CNY_yuan"),
            "currency": _present("CNY", "/payload/currency"),
            "revenue_ratio": _missing(unit="ratio"),
            "binding_status": _present("effective", "/payload/binding_status"),
            "effective_conditions": _present([], "/payload/effective_conditions"),
            "term": _present("一年", "/payload/term"),
            "related_party": _present("no", "/payload/related_party"),
            "performance_uncertainty": _present("low", "/payload/performance_uncertainty"),
            "materiality_basis": None,
        }
    )


def _dividend_payload() -> DividendDistributionPayload:
    missing_date = _missing()
    return DividendDistributionPayload.model_validate(
        {
            "record_year": _present("2025", "/payload/record_year"),
            "base_shares": _present(Decimal("100000000"), "/payload/base_shares", unit="share"),
            "cash_per_10": _present(
                Decimal("2.5"), "/payload/cash_per_10", unit="CNY_per_10_shares"
            ),
            "bonus_per_10": _present(Decimal("0"), "/payload/bonus_per_10", unit="share_per_10"),
            "conversion_per_10": _present(
                Decimal("0"), "/payload/conversion_per_10", unit="share_per_10"
            ),
            "stage": _present("proposal", "/payload/stage"),
            "key_dates": KeyDates.model_validate(
                {
                    "record_date": missing_date,
                    "ex_date": missing_date,
                    "payment_date": missing_date,
                }
            ),
            "tax_note": _present("税前", "/payload/tax_note"),
            "distribution_scope": _missing(),
        }
    )


def _ownership_payload() -> OwnershipChangePayload:
    return OwnershipChangePayload.model_validate(
        {
            "holder": _present("示例股东", "/payload/holder"),
            "holder_role": _present("major_shareholder", "/payload/holder_role"),
            "action": _present("decrease", "/payload/action"),
            "shares": _present(Decimal("100000"), "/payload/shares", unit="share"),
            "ratio_before": _present(Decimal("0.10"), "/payload/ratio_before", unit="ratio"),
            "ratio_after": _present(Decimal("0.09"), "/payload/ratio_after", unit="ratio"),
            "change_ratio": _present(Decimal("0.01"), "/payload/change_ratio", unit="ratio"),
            "method": _present("block_trade", "/payload/method"),
            "price_or_range": PriceRange.model_validate(
                {
                    "lower": _missing(),
                    "upper": _missing(),
                    "currency": _missing(),
                }
            ),
            "completion_status": _present("completed", "/payload/completion_status"),
            "threshold_crossing": _present("none", "/payload/threshold_crossing"),
            "purpose_or_reason": _missing(),
        }
    )


def _analysis_base() -> dict[str, Any]:
    return {
        "schema_version": "extraction.v1",
        "analysis_id": "analysis-1",
        "announcement_version_id": "version-1",
        "announcement": {
            "source": "cninfo",
            "source_announcement_id": "announcement-1",
            "source_url": "https://www.cninfo.com.cn/announcement-1",
            "pdf_url": "https://static.cninfo.com.cn/announcement-1.pdf",
            "issuer_name": _present("示例股份有限公司", "/announcement/issuer_name"),
            "issuer_code": _present("000001", "/announcement/issuer_code"),
            "title": _present("示例公告", "/announcement/title"),
            "publish_at": {
                "value_raw": "2026-01-02T09:00:00+08:00",
                "value_normalized": datetime(2026, 1, 2, 1, tzinfo=UTC),
                "source_record_path": "/announcements/0/publishTime",
                "raw_response_sha256": SHA256,
            },
            "sign_date": _present(date(2026, 1, 1), "/announcement/sign_date"),
            "announcement_number": None,
            "source_query_category": None,
            "content_sha256": SHA256,
            "revision_relation": "none",
            "conflict_flags": [],
        },
        "category_evidence": [_evidence("/predicted_category").model_dump(mode="json")],
        "summary_claims": [],
        "validation": {
            "schema_valid": True,
            "business_rules_valid": True,
            "evidence_valid": True,
            "score_coverage": "1",
            "quality_score": "1",
            "score_status": "eligible",
            "error_codes": [],
            "manual_review_reasons": [],
        },
        "extraction_metadata": {
            "provider": "replay",
            "model_id": "fixture-model",
            "temperature": "0",
            "top_p": "1",
            "system_prompt_hash": SHA256,
            "user_prompt_hash": SHA256,
            "prompt_version": "extract.v1",
            "schema_version": "extraction.v1",
            "input_text_hash": SHA256,
            "coverage_pages": [1],
            "total_pages": 1,
            "omitted_ranges": [],
            "coverage_reason": "all_pages",
            "latency_ms": 0,
            "call_status": "succeeded",
            "parser_version": "parser.v1",
            "classifier_version": "classifier.v1",
            "run_mode": "replay",
        },
    }


def test_zero_is_a_present_decimal_fact_and_missing_is_null() -> None:
    zero = Fact[Decimal].model_validate(_present(Decimal("0"), "/payload/value", unit="ratio"))
    missing = Fact[Decimal].model_validate(_missing(unit="ratio"))

    assert zero.value_normalized == Decimal("0")
    assert zero.missing_reason is None
    assert zero.model_dump(mode="json")["value_normalized"] == "0"
    assert missing.value_normalized is None
    assert missing.missing_reason == MissingReason.SOURCE_MISSING
    assert missing.model_dump(mode="json")["value_normalized"] is None


@pytest.mark.parametrize(
    "invalid_fact",
    [
        {
            "value_raw": None,
            "value_normalized": None,
            "unit": None,
            "evidence": [],
            "missing_reason": None,
            "normalization_notes": [],
        },
        {
            "value_raw": "1.0",
            "value_normalized": Decimal("1.0"),
            "unit": "ratio",
            "evidence": [],
            "missing_reason": None,
            "normalization_notes": [],
        },
        {
            "value_raw": "0",
            "value_normalized": Decimal("0"),
            "unit": "ratio",
            "evidence": [_evidence("/payload/value").model_dump(mode="json")],
            "missing_reason": MissingReason.SOURCE_MISSING,
            "normalization_notes": [],
        },
    ],
)
def test_fact_missingness_and_evidence_gate_rejects_invalid_states(
    invalid_fact: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        Fact[Decimal].model_validate(invalid_fact)


def test_earnings_forecast_rejects_reversed_interval_instead_of_swapping() -> None:
    with pytest.raises(ValidationError, match="forecast lower bound exceeds upper bound"):
        _earnings_payload(forecast_lower=Decimal("200"), forecast_upper=Decimal("100"))


def test_ownership_price_range_rejects_reversed_interval() -> None:
    with pytest.raises(ValidationError, match="price lower bound exceeds upper bound"):
        PriceRange.model_validate(
            {
                "lower": _present(Decimal("20"), "/payload/price_or_range/lower"),
                "upper": _present(Decimal("10"), "/payload/price_or_range/upper"),
                "currency": _present("CNY", "/payload/price_or_range/currency"),
            }
        )


def test_business_validators_reject_ratio_unit_and_cross_field_conflicts() -> None:
    contract = _major_contract_payload().model_dump(mode="json")
    contract["revenue_ratio"] = _present(Decimal("2"), "/payload/revenue_ratio", unit="ratio")
    with pytest.raises(ValidationError, match="revenue ratio must be in"):
        MajorContractPayload.model_validate(contract)

    ownership = _ownership_payload().model_dump(mode="json")
    ownership["change_ratio"] = _present(Decimal("0.5"), "/payload/change_ratio", unit="ratio")
    with pytest.raises(ValidationError, match="conflict"):
        OwnershipChangePayload.model_validate(ownership)


def test_business_validators_reject_negative_dividend_and_extra_fields() -> None:
    dividend = _dividend_payload().model_dump(mode="json")
    dividend["cash_per_10"] = _present(
        Decimal("-1"), "/payload/cash_per_10", unit="CNY_per_10_shares"
    )
    with pytest.raises(ValidationError, match="cannot be negative"):
        DividendDistributionPayload.model_validate(dividend)

    dividend["cash_per_10"] = _present(
        Decimal("1"), "/payload/cash_per_10", unit="CNY_per_10_shares"
    )
    dividend["unexpected"] = "provider drift"
    with pytest.raises(ValidationError):
        DividendDistributionPayload.model_validate(dividend)


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "evidence_valid": False,
            "quality_score": Decimal("0"),
            "score_status": ScoreStatus.ELIGIBLE,
        },
        {
            "score_coverage": Decimal("0.79"),
            "score_status": ScoreStatus.ELIGIBLE,
        },
    ],
)
def test_validation_gates_forbid_eligible_scoring(overrides: dict[str, Any]) -> None:
    data: dict[str, Any] = {
        "schema_valid": True,
        "business_rules_valid": True,
        "evidence_valid": True,
        "score_coverage": Decimal("1"),
        "quality_score": Decimal("1"),
        "score_status": ScoreStatus.ELIGIBLE,
        "error_codes": [],
        "manual_review_reasons": [],
    }
    data.update(overrides)

    with pytest.raises(ValidationError):
        ValidationResult.model_validate(data)


@pytest.mark.parametrize(
    ("category", "payload", "expected_type"),
    [
        (
            AnnouncementCategory.EARNINGS_FORECAST,
            _earnings_payload,
            EarningsForecastAnalysis,
        ),
        (AnnouncementCategory.MAJOR_CONTRACT, _major_contract_payload, MajorContractAnalysis),
        (
            AnnouncementCategory.DIVIDEND_DISTRIBUTION,
            _dividend_payload,
            DividendDistributionAnalysis,
        ),
        (AnnouncementCategory.OWNERSHIP_CHANGE, _ownership_payload, OwnershipChangeAnalysis),
    ],
)
def test_four_category_analysis_union_uses_category_discriminator(
    category: AnnouncementCategory,
    payload: Any,
    expected_type: type[Any],
) -> None:
    raw = _analysis_base()
    raw.update(
        {
            "predicted_category": category,
            "payload": payload().model_dump(mode="json"),
        }
    )

    parsed = analysis_output_adapter.validate_python(raw)

    assert isinstance(parsed, expected_type)
    assert parsed.predicted_category == category


def _component(component: str, *, score: int = 50) -> dict[str, Any]:
    return {
        "component": component,
        "score": score,
        "anchor_id": str(score),
        "yaml_path": f"/categories/earnings_forecast/components/{component}/anchors/{score}",
        "decision_source": DecisionSource.CODE_RULE,
        "rule_id": "test_rule_v1",
        "supporting_field_paths": ["/payload/change_state"],
        "supporting_evidence_ids": ["evidence-change-state"],
        "rationale": "fixture decision",
        "rule_inputs": {"change_state": "increase"},
    }


def _score_artifact_data() -> dict[str, Any]:
    components = [
        _component("materiality"),
        _component("certainty"),
        _component("scope"),
        _component("governance_relevance"),
    ]
    return {
        "score_artifact_id": "score-1",
        "analysis_id": "analysis-1",
        "rubric_version": "rubric_v1",
        "component_decisions": components,
        "coverage_decisions": [],
        "score_coverage": "1",
        "quality_components": QualityComponents(
            evidence_locatability=Decimal("1"),
            schema_business_validation=Decimal("1"),
            text_quality=Decimal("1"),
            cross_field_consistency=Decimal("1"),
            relevant_page_coverage=Decimal("1"),
            inputs={},
        ),
        "raw_quality_score": "1",
        "cap_triggers": [],
        "final_quality_score": "1",
        "score_status": ScoreStatus.ELIGIBLE,
        "importance": "50",
        "direction_decision": DirectionDecision(
            direction=Direction.UNCERTAIN,
            target_dimension=TargetDimension.EARNINGS,
            decision_source=DecisionSource.CODE_RULE,
            rule_id="direction_rule_v1",
            supporting_field_paths=("/payload/change_state",),
            supporting_evidence_ids=("evidence-change-state",),
            rationale="direction is separated from importance",
        ),
        "impact_strength": 3,
        "calculation_trace_hash": SHA256,
    }


def test_score_artifact_requires_exactly_four_distinct_components() -> None:
    data = _score_artifact_data()
    data["component_decisions"][3] = _component("scope")

    with pytest.raises(ValidationError, match="each component exactly once"):
        ScoreArtifact.model_validate(data)


def test_score_artifact_rejects_non_rubric_component_score() -> None:
    data = _score_artifact_data()
    data["component_decisions"][0] = _component("materiality", score=60)

    with pytest.raises(ValidationError):
        ScoreArtifact.model_validate(data)


def test_ineligible_score_cannot_emit_official_importance_or_strength() -> None:
    data = _score_artifact_data()
    data["score_status"] = ScoreStatus.MANUAL_REVIEW

    with pytest.raises(ValidationError, match="cannot emit importance or impact_strength"):
        ScoreArtifact.model_validate(data)


def test_eligible_score_requires_official_importance_and_strength() -> None:
    data = _score_artifact_data()
    data["importance"] = None
    data["impact_strength"] = None

    with pytest.raises(ValidationError, match="require importance and impact_strength"):
        ScoreArtifact.model_validate(data)
