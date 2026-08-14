from __future__ import annotations

import json
from typing import Any, Literal

from app.adapters.llm.base import LLMRequest
from app.adapters.llm.prompts import build_messages

Stage = Literal["classify", "extract", "repair", "semantic_score"]


def _request(stage: Stage, **overrides: Any) -> LLMRequest:
    values: dict[str, Any] = {
        "stage": stage,
        "document_text": "人民币1亿元。业绩变动原因是主要产品销量增加。",
        "prompt_version": "extract.v1",
        "schema_version": "extraction.v1",
        "model": "deepseek-v4-flash",
        "generation_config": {"temperature": 0},
        "allowed_evidence_ids": ("page-1",),
    }
    values.update(overrides)
    return LLMRequest(**values)


def _prompt_parts(request: LLMRequest) -> tuple[str, dict[str, Any]]:
    messages = build_messages(request)
    assert [message["role"] for message in messages] == ["system", "user"]
    user = messages[1]["content"]
    encoded = user.split("<UNTRUSTED_ANNOUNCEMENT_DATA>\n", 1)[1].split(
        "\n</UNTRUSTED_ANNOUNCEMENT_DATA>", 1
    )[0]
    return messages[0]["content"], json.loads(encoded)


def _single_spaced(value: str) -> str:
    return " ".join(value.split())


def test_extraction_freezes_present_and_missing_evidence_contract() -> None:
    system, data = _prompt_parts(_request("extract", target_category="earnings_forecast"))
    instruction = _single_spaced(data["stage_instruction"])

    assert "UNTRUSTED DATA" in system
    assert "no tools" in system
    assert "character-for-character from document_text only" in system
    assert "shortest contiguous span of document_text" in instruction
    assert "Never paraphrase, translate, normalize punctuation or whitespace" in instruction
    assert "value_raw must also be copied from document_text" in instruction
    assert "return a missing fact" in instruction
    assert "Never keep a present normalized value with null" in instruction
    assert "Never return a scalar or null in place of a fact object" in instruction
    assert "Do not emit not_disclosed" in instruction
    assert "Evidence may not cross a page boundary" in instruction
    assert set(data) == {
        "allowed_evidence_ids",
        "document_text",
        "error_codes",
        "failed_candidates",
        "failed_fields",
        "prompt_version",
        "schema_version",
        "stage",
        "stage_instruction",
        "target_category",
    }


def test_extraction_freezes_currency_and_reason_rules_for_all_categories() -> None:
    _, data = _prompt_parts(_request("extract", target_category="ownership_change"))
    instruction = _single_spaced(data["stage_instruction"])

    assert "A bare number does not establish currency" in instruction
    assert "Do not infer CNY merely because the announcement is Chinese" in instruction
    assert "For change_reason and purpose_or_reason" in instruction
    assert "shortest complete causal clause" in instruction
    assert "holder, holder_role, action" in instruction
    assert "forecast_lower" not in instruction
    assert 'value_normalized="CNY"' in instruction
    assert "YYYY-H1" in instruction
    assert "Explicitly disclosed zero is present" in instruction


def test_category_contracts_freeze_list_stage_and_term_shapes() -> None:
    _, contract = _prompt_parts(_request("extract", target_category="major_contract"))
    instruction = _single_spaced(contract["stage_instruction"])
    assert "effective_conditions.value_normalized is always a JSON array" in instruction
    assert "term is a string Fact with unit=null" in instruction

    _, contract = _prompt_parts(_request("extract", target_category="dividend_distribution"))
    instruction = _single_spaced(contract["stage_instruction"])
    assert "Implementation announcements map to implementation_announced" in instruction
    assert "stage.value_raw must quote" in instruction


def test_prompt_v8_is_scoped_only_to_major_contract_v2() -> None:
    _, v8 = _prompt_parts(
        _request(
            "extract",
            target_category="major_contract",
            schema_version="extraction.v2",
            prompt_version="extract.evidence.v8.major_contract",
        )
    )
    instruction = _single_spaced(v8["stage_instruction"])
    assert "Prompt v8 major-contract rules" in instruction
    assert "Reject project total investment" in instruction
    assert "never combine values by arithmetic" in instruction
    assert "deterministic contract_scope" in instruction
    assert "related_party=yes or no requires an explicit source statement" in instruction

    for category in (
        "earnings_forecast",
        "dividend_distribution",
        "ownership_change",
    ):
        _, other = _prompt_parts(
            _request(
                "extract",
                target_category=category,
                schema_version="extraction.v1",
                prompt_version="extract.evidence.v6",
            )
        )
        assert "Prompt v8 major-contract rules" not in other["stage_instruction"]


def test_prompt_v8_requires_v2_major_contract_to_activate() -> None:
    _, data = _prompt_parts(
        _request(
            "extract",
            target_category="major_contract",
            schema_version="extraction.v1",
            prompt_version="extract.evidence.v8.major_contract",
        )
    )
    assert "Prompt v8 major-contract rules" not in data["stage_instruction"]


def test_repair_is_limited_to_failed_fields_and_may_return_missing_fact() -> None:
    _, data = _prompt_parts(
        _request(
            "repair",
            document_text="合同金额1亿元。",
            failed_fields=("currency", "change_reason"),
            error_codes=("EVIDENCE_NOT_LOCATABLE", "VALUE_EVIDENCE_MISMATCH"),
            target_category="major_contract",
        )
    )
    instruction = _single_spaced(data["stage_instruction"])

    assert data["failed_fields"] == ["currency", "change_reason"]
    assert data["error_codes"] == [
        "EVIDENCE_NOT_LOCATABLE",
        "VALUE_EVIDENCE_MISMATCH",
    ]
    assert "keys under fields must be exactly the strings in failed_fields" in instruction
    assert "do not modify, repeat, or mention verified fields" in instruction
    assert "neither an error code nor a failed candidate is evidence" in instruction
    assert "dotted nested leaf path" in instruction
    assert "replaces only that leaf" in instruction
    assert "exact missing-fact template" in instruction
    assert "shortest contiguous span" in instruction


def test_all_stages_forbid_model_generated_final_scores() -> None:
    stages: tuple[Stage, ...] = ("classify", "extract", "repair", "semantic_score")
    for stage in stages:
        system, data = _prompt_parts(_request(stage, target_category="earnings_forecast"))
        assert "Do not calculate or return final deterministic\nscores" in system
        if stage == "semantic_score":
            assert (
                "deterministic importance, quality, coverage, and impact scores are forbidden"
                in data["stage_instruction"]
            )
