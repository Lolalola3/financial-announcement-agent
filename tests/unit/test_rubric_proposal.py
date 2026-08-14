from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.config import PROJECT_ROOT
from app.domain.enums import ExtractionMethod, MissingReason, ScoreStatus
from app.domain.extraction import EarningsForecastAnalysis
from app.domain.facts import Evidence, Fact, SourceValue
from app.domain.payloads import (
    AccountingStatus,
    ChangeState,
    EarningsForecastPayload,
    PrimaryMetric,
)
from app.domain.rubric_proposal import validate_rubric_proposal
from app.rubric import load_rubric

SHA256 = "a" * 64


def _evidence(field_path: str, *, evidence_id: str | None = None) -> Evidence:
    return Evidence(
        evidence_id=evidence_id or f"ev-{field_path.rsplit('/', 1)[-1]}",
        field_path=field_path,
        page=1,
        evidence_text="公告原文中的最短充分证据",
        bbox=None,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash=SHA256,
        locatable=True,
        sufficient=True,
    )


def _present(value: Any, field_path: str, *, unit: str | None = None) -> Fact[Any]:
    return Fact[Any](
        value_raw=str(value),
        value_normalized=value,
        unit=unit,
        evidence=(_evidence(field_path),),
        missing_reason=None,
    )


def _missing(*, unit: str | None = None) -> Fact[Any]:
    return Fact[Any](
        value_raw=None,
        value_normalized=None,
        unit=unit,
        evidence=(),
        missing_reason=MissingReason.SOURCE_MISSING,
    )


def _analysis() -> EarningsForecastAnalysis:
    payload = EarningsForecastPayload(
        period=_present("2025-H1", "/payload/period"),
        primary_metric=_present(
            PrimaryMetric.ATTRIBUTABLE_NET_PROFIT, "/payload/primary_metric"
        ),
        forecast_lower=_present(Decimal("100"), "/payload/forecast_lower", unit="CNY_yuan"),
        forecast_upper=_present(Decimal("200"), "/payload/forecast_upper", unit="CNY_yuan"),
        currency_unit=_present("CNY", "/payload/currency_unit"),
        yoy_lower=_present(Decimal("0.2"), "/payload/yoy_lower", unit="ratio"),
        yoy_upper=_present(Decimal("0.3"), "/payload/yoy_upper", unit="ratio"),
        change_state=_present(ChangeState.INCREASE, "/payload/change_state"),
        change_reason=_present("主营业务改善", "/payload/change_reason"),
        accounting_status=_present(AccountingStatus.UNAUDITED, "/payload/accounting_status"),
        prior_period_value=_missing(unit="CNY_yuan"),
        small_base_guard_reason=None,
    )
    return EarningsForecastAnalysis.model_validate(
        {
            "analysis_id": "analysis-rubric-1",
            "announcement_version_id": "version-1",
            "announcement": {
                "source": "cninfo",
                "source_announcement_id": "announcement-1",
                "source_url": "https://www.cninfo.com.cn/announcement-1",
                "pdf_url": "https://static.cninfo.com.cn/announcement-1.pdf",
                "issuer_name": _present("示例股份有限公司", "/announcement/issuer_name"),
                "issuer_code": _present("000001", "/announcement/issuer_code"),
                "title": _present("业绩预告", "/announcement/title"),
                "publish_at": SourceValue[datetime](
                    value_raw="2026-01-02T09:00:00+08:00",
                    value_normalized=datetime(2026, 1, 2, 1, tzinfo=UTC),
                    source_record_path="/announcements/0/publishTime",
                    raw_response_sha256=SHA256,
                ),
                "sign_date": _present(date(2026, 1, 1), "/announcement/sign_date"),
                "content_sha256": SHA256,
            },
            "predicted_category": "earnings_forecast",
            "category_evidence": (
                _evidence("/predicted_category", evidence_id="ev-category"),
            ),
            "payload": payload,
            "summary_claims": (),
            "validation": {
                "schema_valid": True,
                "business_rules_valid": True,
                "evidence_valid": True,
                "score_coverage": Decimal("1"),
                "quality_score": Decimal("1"),
                "score_status": ScoreStatus.ELIGIBLE,
            },
            "extraction_metadata": {
                "provider": "replay",
                "model_id": "fixture-model",
                "temperature": Decimal("0"),
                "top_p": Decimal("1"),
                "system_prompt_hash": SHA256,
                "user_prompt_hash": SHA256,
                "prompt_version": "extract.v1",
                "input_text_hash": SHA256,
                "coverage_pages": (1,),
                "total_pages": 1,
                "coverage_reason": "all_pages",
                "latency_ms": 0,
                "call_status": "succeeded",
                "parser_version": "parser.v1",
                "classifier_version": "classifier.v1",
                "run_mode": "replay",
            },
        }
    )


def _proposal() -> dict[str, Any]:
    support = {
        "materiality": ("50", "/payload/yoy_lower", "ev-yoy_lower"),
        "certainty": ("50", "/payload/accounting_status", "ev-accounting_status"),
        "scope": ("50", "/payload/period", "ev-period"),
        "governance_relevance": ("25", "/payload/change_reason", "ev-change_reason"),
    }
    return {
        "proposal_version": "rubric_proposal.v1",
        "analysis_id": "analysis-rubric-1",
        "rubric_version": "rubric_v1",
        "component_proposals": [
            {
                "component": component,
                "anchor_id": anchor,
                "supporting_field_paths": [field_path],
                "supporting_evidence_ids": [evidence_id],
                "rationale": "仅依据已验证字段与离散档位提出候选",
            }
            for component, (anchor, field_path, evidence_id) in support.items()
        ],
        "direction_proposal": {
            "direction": "uncertain",
            "supporting_field_paths": ["/predicted_category"],
            "supporting_evidence_ids": ["ev-category"],
            "rationale": "类别本身不足以判定正负方向",
        },
    }


def _validate(raw: dict[str, Any]) -> Any:
    return validate_rubric_proposal(
        raw,
        _analysis(),
        load_rubric(PROJECT_ROOT / "config" / "rubric_v1.yaml"),
    )


def test_valid_proposal_separates_formal_whitelist_from_audit_only_components() -> None:
    result = _validate(_proposal())

    assert result.accepted is True
    assert {item.component for item in result.formally_adoptable_components} == {
        "scope",
        "governance_relevance",
    }
    assert {item.component for item in result.audit_only_components} == {
        "materiality",
        "certainty",
    }
    assert result.formally_adoptable_direction is not None
    assert result.rejections == ()


def test_recursively_rejects_nested_deterministic_score_owned_fields() -> None:
    raw = _proposal()
    raw["component_proposals"][0]["debug"] = {
        "candidate": [{"final_score": 88}, {"quality": {"cap": 0.9}}]
    }

    result = _validate(raw)

    assert result.accepted is False
    assert {item.code for item in result.rejections} == {"FORBIDDEN_KEY"}
    assert any(item.location.endswith("/final_score") for item in result.rejections)
    assert any(item.location.endswith("/quality") for item in result.rejections)
    assert any(item.location.endswith("/cap") for item in result.rejections)


def test_rejects_anchor_not_defined_by_category_rubric() -> None:
    raw = _proposal()
    raw["component_proposals"][2]["anchor_id"] = "60"

    result = _validate(raw)

    assert result.accepted is False
    assert any(item.code == "INVALID_ANCHOR" for item in result.rejections)


def test_rejects_unvalidated_evidence_and_path_mismatch() -> None:
    raw = _proposal()
    raw["component_proposals"][2]["supporting_evidence_ids"] = [
        "ev-change_reason",
        "ev-does-not-exist",
    ]

    result = _validate(raw)

    assert result.accepted is False
    assert any(item.code == "EVIDENCE_PATH_MISMATCH" for item in result.rejections)
    assert any(item.code == "EVIDENCE_ID_NOT_VALIDATED" for item in result.rejections)


def test_rejects_duplicate_or_missing_component_set_without_partial_adoption() -> None:
    raw = _proposal()
    raw["component_proposals"][3] = dict(raw["component_proposals"][2])

    result = _validate(raw)

    assert result.accepted is False
    assert any(item.code == "COMPONENT_SET_INVALID" for item in result.rejections)
    assert result.formally_adoptable_components == ()
    assert result.audit_only_components == ()
    assert result.formally_adoptable_direction is None


def test_rejects_extra_component_fields_instead_of_silently_accepting_them() -> None:
    raw = _proposal()
    raw["component_proposals"][0]["temperature"] = 0

    result = _validate(raw)

    assert result.accepted is False
    assert any(item.code == "SCHEMA_INVALID" for item in result.rejections)
