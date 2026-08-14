from __future__ import annotations

import hashlib

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.domain.enums import AnnouncementCategory
from app.pipeline.extract import (
    _candidate_failures,
    _layout_aligned_span,
    _stabilize_after_repair_exhaustion,
    extract_with_adapter,
)
from app.pipeline.parse import PageQuality, ParsedDocument, ParsedPage


def _missing() -> dict[str, object]:
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": None,
        "evidence_text": None,
        "missing_reason": "model_missing",
        "normalization_notes": [],
    }


class MalformedRepairAdapter(LLMAdapter):
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def complete(self, request: LLMRequest) -> LLMResponse:
        response_payload = (
            {"not_fields": {}}
            if request.stage == "repair"
            else {
                "predicted_category": "major_contract",
                "payload": self.payload,
            }
        )
        return LLMResponse(
            request_fingerprint=request.fingerprint(),
            payload=response_payload,
            provider="fixture",
            exact_model_id=request.model,
            mode="replay",
        )


def _document() -> ParsedDocument:
    text = "测试股份 000001 重大合同公告 合同金额100万元。" + "公开公告正文" * 30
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
        content_sha256="a" * 64,
        page_count=1,
        pages=(page,),
        coverage_pages=(1,),
        omitted_ranges=(),
        coverage_reason="unit test",
    )


def _ownership_document() -> ParsedDocument:
    text = "issuer ownership 0.10 0.30 0.05 " + "public body " * 30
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
        content_sha256="c" * 64,
        page_count=1,
        pages=(page,),
        coverage_pages=(1,),
        omitted_ranges=(),
        coverage_reason="unit test",
    )


def test_malformed_repair_response_becomes_manual_review_candidate() -> None:
    payload = {
        name: _missing()
        for name in (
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
    payload["amount"] = {
        "value_raw": "100万元",
        "value_normalized": "1000000",
        "unit": "CNY_yuan",
        "evidence_text": "not in document",
        "missing_reason": None,
        "normalization_notes": [],
    }
    payload["materiality_basis"] = None

    analysis, _ = extract_with_adapter(
        document=_document(),
        title="重大合同公告",
        category=AnnouncementCategory.MAJOR_CONTRACT,
        source_metadata={
            "source_announcement_id": "fixture-1",
            "source_url": "https://example.test/item",
            "pdf_url": "https://example.test/item.pdf",
            "issuer_name": "测试股份",
            "issuer_code": "000001",
            "publish_at": "2026-08-12T00:00:00+00:00",
            "raw_response_sha256": "b" * 64,
            "announcement_version_id": "version-1",
        },
        adapter=MalformedRepairAdapter(payload),
        model="fixture",
    )

    assert analysis.payload.amount.value_normalized is None
    assert "REPAIR_EXHAUSTED" in analysis.validation.error_codes
    assert any("amount" in reason for reason in analysis.validation.manual_review_reasons)


def test_post_repair_downgrade_contains_latent_cross_field_failure() -> None:
    document = _ownership_document()
    payload = {
        name: _missing()
        for name in (
            "holder_role",
            "action",
            "shares",
            "method",
            "completion_status",
            "threshold_crossing",
            "purpose_or_reason",
        )
    }
    payload["holder"] = {
        **_missing(),
        "value_raw": "issuer",
        "value_normalized": ["issuer"],
        "evidence_text": "issuer",
        "missing_reason": None,
    }
    for name, value in (
        ("ratio_before", "0.10"),
        ("ratio_after", "0.30"),
        ("change_ratio", "0.05"),
    ):
        payload[name] = {
            **_missing(),
            "value_raw": value,
            "value_normalized": value,
            "unit": "ratio",
            "evidence_text": value,
            "missing_reason": None,
        }
    payload["price_or_range"] = {
        "lower": _missing(),
        "upper": _missing(),
        "currency": _missing(),
    }

    failed, _codes = _candidate_failures(
        document, AnnouncementCategory.OWNERSHIP_CHANGE, payload
    )
    stabilized, exhausted, error_codes = _stabilize_after_repair_exhaustion(
        document,
        AnnouncementCategory.OWNERSHIP_CHANGE,
        payload,
        failed,
        "extraction.v1",
    )

    assert failed == ("holder",)
    assert set(exhausted) == {"holder", "ratio_before", "ratio_after", "change_ratio"}
    assert "LLM_INVALID_JSON" in error_codes
    assert _candidate_failures(
        document, AnnouncementCategory.OWNERSHIP_CHANGE, stabilized
    ) == ((), ())


def test_pdf_whitespace_layout_is_reconciled_to_exact_source_characters() -> None:
    source = "归属于上市公司\n股东的净利润"

    assert _layout_aligned_span(source, "归属于上市公司股东的净利润") == source
    assert _layout_aligned_span(source, "归属于上市公司股东净利润") is None
    assert _layout_aligned_span(source, "归属于上市公司\uff0c股东的净利润") is None
