"""Deterministic major-contract structure and lifecycle helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.domain.facts import DerivedValue
from app.domain.payloads import ContractScope

_AGGREGATE_MARKERS = ("合计", "总计", "累计中标", "签约合同总金额")
_MULTI_MARKERS = ("多个合同", "多份合同", "五项合同", "分别签署", "各合同", "合同一", "合同二")


def derive_contract_scope(payload: Mapping[str, Any]) -> DerivedValue[ContractScope]:
    """Derive whether the scalar MVP payload has a defensible contract unit."""

    texts: list[str] = []
    evidence_ids: list[str] = []
    input_paths: list[str] = []
    for name, candidate in payload.items():
        if not isinstance(candidate, Mapping):
            continue
        raw = candidate.get("value_raw")
        evidence = candidate.get("evidence_text")
        if isinstance(raw, str):
            texts.append(raw)
        if isinstance(evidence, str):
            texts.append(evidence)
        if raw is not None or evidence is not None:
            input_paths.append(f"/payload/{name}")
        evidence_id = candidate.get("evidence_id")
        if isinstance(evidence_id, str):
            evidence_ids.append(evidence_id)
    joined = "\n".join(texts)
    if any(marker in joined for marker in _MULTI_MARKERS):
        if any(marker in joined for marker in _AGGREGATE_MARKERS):
            scope = ContractScope.EXPLICIT_AGGREGATE
            note = (
                "multiple contracts were retained only because the source explicitly "
                "aggregates them"
            )
        else:
            scope = ContractScope.MULTI_CONTRACT_UNRESOLVED
            note = "multiple contracts have no single source-supported scalar representation"
    elif any(marker in joined for marker in _AGGREGATE_MARKERS):
        scope = ContractScope.EXPLICIT_AGGREGATE
        note = "the source explicitly labels an aggregate contract value"
    elif joined:
        scope = ContractScope.SINGLE_CONTRACT
        note = "no multi-contract marker was observed in the model-supplied source spans"
    else:
        scope = ContractScope.AMBIGUOUS
        note = "no source spans were available for a contract-scope decision"
    return DerivedValue(
        value=scope,
        rule_id="contract_scope_v2",
        input_field_paths=tuple(dict.fromkeys(input_paths)),
        supporting_evidence_ids=tuple(dict.fromkeys(evidence_ids)),
        derivation_notes=(note,),
    )
