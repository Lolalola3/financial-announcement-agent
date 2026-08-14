from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.domain.enums import ExtractionMethod, MissingReason
from app.domain.facts import DerivedValue, Evidence, Fact
from app.domain.payloads import (
    BindingStatus,
    BindingStatusV2,
    ContractScope,
    IssuerRole,
    MajorContractPayload,
    MajorContractPayloadV2,
    Ternary,
    Uncertainty,
)
from app.pipeline.contracts import derive_contract_scope


def _evidence(field: str, text: str) -> Evidence:
    return Evidence(
        evidence_id=f"ev-{field}",
        field_path=f"/payload/{field}",
        page=1,
        evidence_text=text,
        bbox=None,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash="a" * 64,
        locatable=True,
    )


def _present(
    field: str,
    normalized: object,
    raw: str,
    *,
    unit: str | None = None,
) -> Fact[object]:
    return Fact(
        value_raw=raw,
        value_normalized=normalized,
        unit=unit,
        evidence=(_evidence(field, raw),),
        missing_reason=None,
        normalization_notes=(),
    )


def _missing(*, unit: str | None = None) -> Fact[object]:
    return Fact(
        value_raw=None,
        value_normalized=None,
        unit=unit,
        evidence=(),
        missing_reason=MissingReason.SOURCE_MISSING,
        normalization_notes=(),
    )


def _scope(value: ContractScope) -> DerivedValue[ContractScope]:
    return DerivedValue(
        value=value,
        rule_id="contract_scope_v2",
        input_field_paths=("/payload/counterparty", "/payload/subject", "/payload/amount"),
        supporting_evidence_ids=("ev-contract-scope",),
        derivation_notes=("unit-test decision trace",),
    )


def _v1_payload(*, binding_status: str) -> dict[str, object]:
    return {
        "issuer_role": _present("issuer_role", IssuerRole.SELLER, "公司作为乙方"),
        "counterparty": _present("counterparty", "甲方科技有限公司", "甲方科技有限公司"),
        "subject": _present("subject", "智慧交通系统设备", "智慧交通系统设备"),
        "amount": _present("amount", Decimal("300000000"), "人民币3亿元", unit="CNY_yuan"),
        "currency": _present("currency", "CNY", "人民币"),
        "revenue_ratio": _missing(unit="ratio"),
        "binding_status": _present("binding_status", binding_status, "合同已终止"),
        "effective_conditions": _missing(),
        "term": _missing(),
        "related_party": _present(
            "related_party",
            Ternary.NO,
            "交易对方与公司不存在关联关系",
        ),
        "performance_uncertainty": _present(
            "performance_uncertainty",
            Uncertainty.HIGH,
            "合同已终止;后续不再履行",
        ),
        "materiality_basis": None,
    }


def test_extraction_v1_remains_frozen_while_v2_accepts_terminated() -> None:
    v1 = _v1_payload(binding_status=BindingStatusV2.TERMINATED.value)

    with pytest.raises(ValidationError, match="binding_status"):
        MajorContractPayload.model_validate(v1)

    v2 = {
        **v1,
        "contract_scope": _scope(ContractScope.SINGLE_CONTRACT),
    }
    parsed = MajorContractPayloadV2.model_validate(v2)

    assert "terminated" not in {item.value for item in BindingStatus}
    assert parsed.binding_status.value_normalized is BindingStatusV2.TERMINATED
    assert parsed.contract_scope.value is ContractScope.SINGLE_CONTRACT


def test_v1_payload_does_not_silently_gain_v2_contract_scope() -> None:
    v1 = _v1_payload(binding_status=BindingStatus.COMPLETED.value)
    v1["contract_scope"] = _scope(ContractScope.SINGLE_CONTRACT)

    with pytest.raises(ValidationError, match="contract_scope"):
        MajorContractPayload.model_validate(v1)


def test_unresolved_multi_contract_cannot_be_collapsed_into_scalar_facts() -> None:
    payload = {
        **_v1_payload(binding_status=BindingStatusV2.EFFECTIVE.value),
        "contract_scope": _scope(ContractScope.MULTI_CONTRACT_UNRESOLVED),
    }

    with pytest.raises(ValidationError, match="unresolved multi-contract"):
        MajorContractPayloadV2.model_validate(payload)


@pytest.mark.parametrize(
    "scope",
    [ContractScope.SINGLE_CONTRACT, ContractScope.EXPLICIT_AGGREGATE],
)
def test_single_contract_and_explicit_aggregate_keep_auditable_scope(
    scope: ContractScope,
) -> None:
    payload = {
        **_v1_payload(binding_status=BindingStatusV2.EFFECTIVE.value),
        "contract_scope": _scope(scope),
    }

    parsed = MajorContractPayloadV2.model_validate(payload)

    assert parsed.amount.value_normalized == Decimal("300000000")
    assert parsed.contract_scope.value is scope
    assert parsed.contract_scope.rule_id == "contract_scope_v2"
    assert parsed.contract_scope.input_field_paths
    assert parsed.contract_scope.supporting_evidence_ids


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ("本公司与甲方科技签署一份设备合同", ContractScope.SINGLE_CONTRACT),
        (
            "本公司分别签署多份合同,签约合同总金额合计人民币3亿元",
            ContractScope.EXPLICIT_AGGREGATE,
        ),
        (
            "本公司分别签署多份合同,各合同金额及对方不同",
            ContractScope.MULTI_CONTRACT_UNRESOLVED,
        ),
    ],
)
def test_contract_scope_is_derived_from_source_spans_not_model_authority(
    evidence: str,
    expected: ContractScope,
) -> None:
    derived = derive_contract_scope(
        {
            "subject": {
                "value_raw": evidence,
                "evidence_text": evidence,
                "evidence_id": "ev-source-span",
            }
        }
    )

    assert derived.value is expected
    assert derived.rule_id == "contract_scope_v2"
    assert derived.input_field_paths == ("/payload/subject",)
    assert derived.supporting_evidence_ids == ("ev-source-span",)
