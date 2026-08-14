"""Field-aware evidence sufficiency gates for extraction.v2.

Location is necessary but not sufficient: a short span must also identify what a
value means.  These conservative lexical gates deliberately prefer review over
accepting a context-free number or label.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.domain.enums import AnnouncementCategory

_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_MONEY_MARKERS_PLAIN = (
    "人民币",
    "元",
    "万元",
    "亿元",
    "港元",
    "美元",
    "USD",
    "欧元",
    "EUR",
    "迪拉姆",
    "MAD",
)
_AMOUNT_SEMANTICS_PLAIN = (
    "合同金额",
    "合同总金额",
    "合同总额",
    "合同价款",
    "合同总价",
    "中标金额",
    "签约金额",
    "成交金额",
    "含税金额",
)
_AMOUNT_EXCLUSIONS_PLAIN = (
    "项目预算",
    "项目总投资",
    "总投资",
    "授信额度",
    "信用额度",
    "采购上限",
    "投资预算",
)
_MONEY_MARKERS = ("人民币", "元", "万元", "亿元", "美元", "USD", "欧元", "EUR")
_AMOUNT_SEMANTICS = ("合同金额", "中标金额", "签约金额", "交易金额", "合同价", "价款", "合计")
_RATIO_MARKERS = ("%", "\uff05", "比例", "占")
_ROLE_MARKERS = ("发包人", "承包人", "甲方", "乙方", "买方", "卖方", "招标人", "中标人")
_SUBJECT_MARKERS = ("项目名称", "合同标的", "合同内容", "项目", "工程", "采购", "服务")
_RELATED_MARKERS = ("关联交易", "关联关系", "关联方", "不构成关联")
_BINDING_MARKERS = (
    "意向",
    "框架",
    "预中标",
    "中标通知",
    "签署",
    "签订",
    "生效",
    "履行",
    "交付",
    "完成",
    "终止",
    "解除",
)
_CONDITION_MARKERS = ("生效条件", "先决条件", "尚需", "经批准", "审批", "条件")
_TERM_MARKERS = ("合同期限", "履约期限", "工期", "服务期", "有效期", "个月", "年")
_UNCERTAINTY_MARKERS = ("不确定", "风险", "可能", "取决于")


def _semantic_text(text: str) -> str:
    """Add a conservative semantic view for common PDF mojibake.

    The original span remains the evidence of record. The repaired view is
    used only for keyword gates and never replaces the citation.
    """

    candidates = [text]
    try:
        repaired = text.encode("latin-1").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    else:
        if repaired != text:
            candidates.append(repaired)
    return "\n".join(candidates)


class EvidenceDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sufficient: bool
    error_codes: tuple[str, ...] = ()
    manual_review_required: bool = False
    reason: str | None = None


class EvidencePolicyV2:
    version = "evidence_sufficiency_v2"

    def evaluate(
        self,
        *,
        category: AnnouncementCategory,
        field_path: str,
        evidence_text: str,
        value_raw: str,
        value_normalized: object,
        unit: str | None,
    ) -> EvidenceDecision:
        if not evidence_text.strip() or not value_raw.strip():
            return self._reject("empty evidence or raw value")
        if value_raw not in evidence_text and "".join(value_raw.split()) not in "".join(
            evidence_text.split()
        ):
            return self._reject("raw value is not contained in evidence")
        if category != AnnouncementCategory.MAJOR_CONTRACT:
            return EvidenceDecision(sufficient=True)

        semantic_text = _semantic_text(evidence_text)
        field = field_path.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
        if field == "amount":
            if not _NUMBER.search(evidence_text):
                return self._reject("amount evidence has no number")
            if not any(
                marker in semantic_text
                for marker in (*_MONEY_MARKERS, *_MONEY_MARKERS_PLAIN)
            ):
                return self._reject("amount evidence has no currency or denomination")
            if not any(
                marker in semantic_text
                for marker in (*_AMOUNT_SEMANTICS, *_AMOUNT_SEMANTICS_PLAIN)
            ):
                return self._reject("amount evidence has no contract-amount semantics")
            if any(
                marker in semantic_text
                for marker in (
                    "总投资",
                    "项目预算",
                    "投资预算",
                    "授信",
                    *_AMOUNT_EXCLUSIONS_PLAIN,
                )
            ):
                return self._reject("budget, investment, or credit is not a contract amount")
        elif field == "currency":
            if not any(
                marker in semantic_text
                for marker in (*_MONEY_MARKERS, *_MONEY_MARKERS_PLAIN)
            ):
                return self._reject("currency is not explicit")
        elif field == "revenue_ratio":
            if not any(marker in evidence_text for marker in _RATIO_MARKERS) or not any(
                marker in evidence_text for marker in ("营业收入", "营收")
            ):
                return self._reject("ratio is not tied to issuer revenue")
        elif field in {"issuer_role", "counterparty"}:
            if not any(marker in evidence_text for marker in _ROLE_MARKERS):
                return self._reject("entity is not tied to a contract role")
            if field == "counterparty" and value_raw.strip() in _ROLE_MARKERS:
                return self._reject("counterparty contains a role label but no entity")
        elif field == "subject":
            if not any(marker in evidence_text for marker in _SUBJECT_MARKERS):
                return self._reject("subject lacks project or contract semantics")
            if value_raw.strip() in _SUBJECT_MARKERS:
                return self._reject("subject contains only a generic label")
        elif field == "related_party":
            if not any(marker in evidence_text for marker in _RELATED_MARKERS):
                return self._reject("related-party status is not explicit")
        elif field == "binding_status":
            if not any(marker in evidence_text for marker in _BINDING_MARKERS):
                return self._reject("binding lifecycle is not explicit")
        elif field == "effective_conditions":
            if not any(marker in evidence_text for marker in _CONDITION_MARKERS):
                return self._reject("effective condition is not explicit")
        elif field == "term":
            if not any(marker in evidence_text for marker in _TERM_MARKERS):
                return self._reject("term semantics are not explicit")
        elif field == "performance_uncertainty":
            if not any(marker in evidence_text for marker in _UNCERTAINTY_MARKERS):
                return self._reject("performance uncertainty is not explicit")

        if isinstance(value_normalized, (int, float)) and unit is None and field in {
            "amount",
            "revenue_ratio",
        }:
            return self._reject("numeric fact has no normalized unit")
        return EvidenceDecision(sufficient=True)

    @staticmethod
    def _reject(reason: str) -> EvidenceDecision:
        return EvidenceDecision(
            sufficient=False,
            error_codes=("EVIDENCE_INSUFFICIENT_FIELD",),
            manual_review_required=True,
            reason=reason,
        )


def evaluate_evidence_candidate(
    *,
    category: AnnouncementCategory,
    field_path: str,
    candidate: dict[str, Any],
) -> EvidenceDecision:
    """Small functional boundary used by extraction and unit tests."""

    return EvidencePolicyV2().evaluate(
        category=category,
        field_path=field_path,
        evidence_text=str(candidate.get("evidence_text") or ""),
        value_raw=str(candidate.get("value_raw") or ""),
        value_normalized=candidate.get("value_normalized"),
        unit=candidate.get("unit"),
    )
