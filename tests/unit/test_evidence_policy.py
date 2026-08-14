from __future__ import annotations

import hashlib
from typing import Any

import pytest
from pydantic import ValidationError

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.domain.enums import AnnouncementCategory, ScoreStatus
from app.pipeline.evidence_policy import EvidencePolicyV2
from app.pipeline.extract import extract_with_adapter
from app.pipeline.parse import PageQuality, ParsedDocument, ParsedPage


def _evaluate(
    field: str,
    evidence: str,
    raw: str,
    normalized: object,
    unit: str | None = None,
):
    return EvidencePolicyV2().evaluate(
        category=AnnouncementCategory.MAJOR_CONTRACT,
        field_path=f"/payload/{field}",
        evidence_text=evidence,
        value_raw=raw,
        value_normalized=normalized,
        unit=unit,
    )


@pytest.mark.parametrize(
    ("field", "evidence", "raw", "normalized", "unit"),
    [
        ("amount", "100", "100", "100", "CNY_yuan"),
        ("amount", "本项目总投资约3亿元", "3亿元", "300000000", "CNY_yuan"),
        ("amount", "银行授信额度不超过5亿元", "5亿元", "500000000", "CNY_yuan"),
        ("issuer_role", "董事会", "董事会", "seller", None),
        ("counterparty", "甲方", "甲方", "甲方科技有限公司", None),
        ("subject", "项目", "项目", "智慧交通系统", None),
        ("related_party", "是", "是", "yes", None),
        ("binding_status", "合同", "合同", "effective", None),
    ],
)
def test_weak_or_wrong_semantic_evidence_is_rejected_with_a_stable_code(
    field: str,
    evidence: str,
    raw: str,
    normalized: object,
    unit: str | None,
) -> None:
    decision = _evaluate(field, evidence, raw, normalized, unit)

    assert decision.sufficient is False
    assert decision.error_codes
    assert all(code.startswith("EVIDENCE_INSUFFICIENT") for code in decision.error_codes)
    assert decision.manual_review_required is True
    assert decision.reason


@pytest.mark.parametrize(
    ("field", "evidence", "raw", "normalized", "unit"),
    [
        (
            "amount",
            "本次签署合同的合同金额合计为人民币3亿元",
            "人民币3亿元",
            "300000000",
            "CNY_yuan",
        ),
        (
            "issuer_role",
            "本公司作为乙方负责设备供货",
            "作为乙方",
            "seller",
            None,
        ),
        (
            "counterparty",
            "合同甲方为甲方科技有限公司",
            "甲方科技有限公司",
            "甲方科技有限公司",
            None,
        ),
        (
            "subject",
            "合同标的为智慧交通系统设备",
            "智慧交通系统设备",
            "智慧交通系统设备",
            None,
        ),
        (
            "related_party",
            "交易对方与公司不存在关联关系",
            "不存在关联关系",
            "no",
            None,
        ),
        (
            "binding_status",
            "双方已签署正式合同;合同自签字盖章之日起生效",
            "已签署正式合同",
            "effective",
            None,
        ),
    ],
)
def test_semantically_complete_evidence_passes(
    field: str,
    evidence: str,
    raw: str,
    normalized: object,
    unit: str | None,
) -> None:
    decision = _evaluate(field, evidence, raw, normalized, unit)

    assert decision.sufficient is True
    assert decision.error_codes == ()
    assert decision.manual_review_required is False
    assert decision.reason is None


def test_amount_requires_contract_semantics_number_and_currency_unit() -> None:
    decision = _evaluate(
        "amount",
        "合同金额合计为300000000",
        "300000000",
        "300000000",
        "CNY_yuan",
    )

    assert decision.sufficient is False
    assert decision.error_codes


@pytest.mark.parametrize(
    "evidence",
    (
        "合同总金额: 3.59亿元 (含税)",
        "ºÏÍ¬×Ü½ð¶î£º3.59ÒÚÔª£¨º¬Ë°£©",  # noqa: RUF001 - real PDF mojibake
    ),
)
def test_amount_accepts_original_or_common_pdf_mojibake_semantics(
    evidence: str,
) -> None:
    decision = _evaluate(
        "amount",
        evidence,
        "3.59",
        "359000000",
        "CNY_yuan",
    )

    assert decision.sufficient is True
    assert decision.error_codes == ()


@pytest.mark.parametrize(
    "evidence",
    ("项目总投资3.59亿元", "授信额度3.59亿元"),
)
def test_amount_rejects_explicit_budget_or_credit_even_with_money_unit(
    evidence: str,
) -> None:
    decision = _evaluate(
        "amount",
        evidence,
        "3.59亿元",
        "359000000",
        "CNY_yuan",
    )

    assert decision.sufficient is False
    assert decision.manual_review_required is True


def test_evidence_policy_decision_is_frozen_and_has_no_untrusted_payload() -> None:
    decision = _evaluate(
        "subject",
        "合同标的为智慧交通系统设备",
        "智慧交通系统设备",
        "智慧交通系统设备",
    )

    with pytest.raises(ValidationError):
        decision.sufficient = False
    assert "合同标的" not in decision.model_dump_json()


# Kept here rather than in an integration fixture: this is a small deterministic
# candidate used by the Lead's extraction integration tests.  Its hash makes it
# easy to assert that expanding evidence does not mutate the normalized value.
def expanded_amount_candidate() -> dict[str, Any]:
    evidence = "本次签署合同的合同金额合计为人民币3亿元"
    return {
        "value_raw": "人民币3亿元",
        "value_normalized": "300000000",
        "unit": "CNY_yuan",
        "evidence_text": evidence,
        "missing_reason": None,
        "normalization_notes": [
            f"expanded-evidence-sha256={hashlib.sha256(evidence.encode()).hexdigest()}"
        ],
    }


def _missing_candidate() -> dict[str, Any]:
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": None,
        "evidence_text": None,
        "missing_reason": "source_missing",
        "normalization_notes": [],
    }


def _contract_payload(amount: dict[str, Any]) -> dict[str, Any]:
    payload = {
        field: _missing_candidate()
        for field in (
            "issuer_role",
            "counterparty",
            "subject",
            "currency",
            "revenue_ratio",
            "binding_status",
            "effective_conditions",
            "term",
            "related_party",
            "performance_uncertainty",
        )
    }
    payload["amount"] = amount
    payload["materiality_basis"] = None
    return payload


class ExpandOnceAdapter(LLMAdapter):
    def __init__(self) -> None:
        self.stages: list[str] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.stages.append(request.stage)
        if request.stage == "repair":
            response = {"fields": {"amount": expanded_amount_candidate()}}
        elif "FAIL_ITEM" in request.document_text:
            response = {
                "predicted_category": "major_contract",
                "payload": _contract_payload(
                    {
                        "value_raw": "3",
                        "value_normalized": "300000000",
                        "unit": "CNY_yuan",
                        "evidence_text": "3",
                        "missing_reason": None,
                        "normalization_notes": [],
                    }
                ),
            }
        else:
            response = {
                "predicted_category": "major_contract",
                "payload": _contract_payload(_missing_candidate()),
            }
        return LLMResponse(
            request_fingerprint=request.fingerprint(),
            payload=response,
            provider="fixture",
            exact_model_id=request.model,
            mode="replay",
        )


def _document(marker: str) -> ParsedDocument:
    text = (
        f"测试股份 000001 重大合同公告 {marker} "
        "本次签署合同的合同金额合计为人民币3亿元 "
        + "公开公告正文" * 30
    )
    page = ParsedPage(
        page=1,
        raw_text=text,
        normalized_text=text,
        text_hash=hashlib.sha256(text.encode()).hexdigest(),
        blocks=(),
        words=(),
        quality=PageQuality(
            effective_characters=len(text),
            printable_ratio=1,
            replacement_ratio=0,
            image_count=0,
            usable=True,
            reasons=(),
        ),
    )
    return ParsedDocument(
        content_sha256=hashlib.sha256(marker.encode()).hexdigest(),
        page_count=1,
        pages=(page,),
        coverage_pages=(1,),
        omitted_ranges=(),
        coverage_reason="unit test",
    )


def _metadata(item: str) -> dict[str, str]:
    return {
        "source_announcement_id": item,
        "source_url": f"https://example.test/{item}",
        "pdf_url": f"https://example.test/{item}.pdf",
        "issuer_name": "测试股份",
        "issuer_code": "000001",
        "publish_at": "2026-08-13T00:00:00+00:00",
        "raw_response_sha256": "b" * 64,
        "announcement_version_id": f"version-{item}",
    }


def test_one_evidence_expansion_then_downgrade_routes_review_and_next_item_continues() -> None:
    adapter = ExpandOnceAdapter()
    failed, _ = extract_with_adapter(
        document=_document("FAIL_ITEM"),
        title="重大合同公告",
        category=AnnouncementCategory.MAJOR_CONTRACT,
        source_metadata=_metadata("failed"),
        adapter=adapter,
        model="fixture",
        schema_version="extraction.v2",
    )

    assert adapter.stages == ["extract", "repair"]
    assert failed.payload.amount.value_normalized is None
    assert failed.validation.evidence_valid is False
    assert failed.validation.score_status is ScoreStatus.MANUAL_REVIEW
    assert "EVIDENCE_INSUFFICIENT_FIELD" in failed.validation.error_codes
    assert "REPAIR_EXHAUSTED" in failed.validation.error_codes

    succeeded, _ = extract_with_adapter(
        document=_document("NEXT_ITEM"),
        title="重大合同公告",
        category=AnnouncementCategory.MAJOR_CONTRACT,
        source_metadata=_metadata("next"),
        adapter=adapter,
        model="fixture",
        schema_version="extraction.v2",
    )

    assert succeeded.schema_version == "extraction.v2"
    assert succeeded.validation.evidence_valid is True
    assert adapter.stages == ["extract", "repair", "extract"]
