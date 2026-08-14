from __future__ import annotations

import pytest

from app.adapters.llm.base import LLMRequest
from app.adapters.llm.replay import ReplayLLMAdapter
from app.pipeline.extract import _downgrade_failed_evidence_fields
from app.pipeline.repair import RepairError, repair_failed_fields_once


def _adapter(request: LLMRequest, payload: dict[str, object]) -> ReplayLLMAdapter:
    return ReplayLLMAdapter({request.fingerprint(): payload})


def _request(original: dict[str, object] | None = None) -> LLMRequest:
    original = original or {"amount": {"value": None}, "counterparty": {"value": "immutable"}}
    return LLMRequest(
        stage="repair",
        document_text="allowed evidence only",
        prompt_version="repair.evidence.v6",
        schema_version="extraction.v1",
        model="fixture",
        generation_config={"temperature": 0, "top_p": 1, "maximum_attempts": 1},
        allowed_evidence_ids=("ev-1",),
        failed_fields=("amount",),
        error_codes=("AMOUNT_MISSING",),
        failed_candidates={"amount": original["amount"]},
    )


def test_repair_only_changes_failed_fields_and_returns_diff() -> None:
    original = {"amount": {"value": None}, "counterparty": {"value": "immutable"}}
    request = _request(original)
    repaired, diff = repair_failed_fields_once(
        original_payload=original,
        failed_fields=("amount",),
        error_codes=("AMOUNT_MISSING",),
        allowed_evidence_ids=("ev-1",),
        evidence_text="allowed evidence only",
        adapter=_adapter(request, {"fields": {"amount": {"value": "10"}}}),
        model="fixture",
    )
    assert repaired["amount"] == {"value": "10"}
    assert repaired["counterparty"] == original["counterparty"]
    assert diff[0]["before"] == {"value": None}


def test_repair_rejects_verified_field_rewrite() -> None:
    original = {"amount": {}, "counterparty": {}}
    request = _request(original)
    with pytest.raises(RepairError, match="verified or unknown"):
        repair_failed_fields_once(
            original_payload=original,
            failed_fields=("amount",),
            error_codes=("AMOUNT_MISSING",),
            allowed_evidence_ids=("ev-1",),
            evidence_text="allowed evidence only",
            adapter=_adapter(
                request,
                {"fields": {"amount": {"value": "10"}, "counterparty": {"value": "bad"}}},
            ),
            model="fixture",
        )


def test_repair_changes_only_requested_nested_leaf() -> None:
    missing = {"value_normalized": None}
    original = {
        "key_dates": {
            "record_date": missing,
            "ex_date": {"value_normalized": "2026-08-01"},
            "payment_date": {"value_normalized": "2026-08-02"},
        }
    }
    request = LLMRequest(
        stage="repair",
        document_text="allowed evidence only",
        prompt_version="repair.evidence.v6",
        schema_version="extraction.v1",
        model="fixture",
        generation_config={"temperature": 0, "top_p": 1, "maximum_attempts": 1},
        allowed_evidence_ids=("ev-1",),
        failed_fields=("key_dates.record_date",),
        error_codes=("DATE_MISSING",),
        failed_candidates={"key_dates.record_date": missing},
    )

    repaired, diff = repair_failed_fields_once(
        original_payload=original,
        failed_fields=("key_dates.record_date",),
        error_codes=("DATE_MISSING",),
        allowed_evidence_ids=("ev-1",),
        evidence_text="allowed evidence only",
        adapter=_adapter(
            request,
            {"fields": {"key_dates.record_date": {"value_normalized": "2026-07-31"}}},
        ),
        model="fixture",
    )

    assert repaired["key_dates"]["record_date"]["value_normalized"] == "2026-07-31"
    assert repaired["key_dates"]["ex_date"] == original["key_dates"]["ex_date"]
    assert repaired["key_dates"]["payment_date"] == original["key_dates"]["payment_date"]
    assert diff[0]["field"] == "key_dates.record_date"


def test_second_evidence_failure_becomes_missing_without_touching_verified_fields() -> None:
    original = {
        "change_reason": {
            "value_raw": "paraphrase",
            "value_normalized": "paraphrase",
            "unit": None,
            "evidence_text": "unlocatable paraphrase",
            "missing_reason": None,
            "normalization_notes": [],
        },
        "period": {"value_normalized": "2026 H1"},
    }

    downgraded = _downgrade_failed_evidence_fields(original, ("change_reason",))

    assert downgraded["period"] == original["period"]
    assert downgraded["change_reason"]["value_normalized"] is None
    assert downgraded["change_reason"]["evidence_text"] is None
    assert downgraded["change_reason"]["missing_reason"] == "model_missing"


def test_nested_evidence_failure_downgrades_only_failed_leaf() -> None:
    original = {
        "price_or_range": {
            "lower": {"value_normalized": "bad"},
            "upper": {"value_normalized": "12"},
            "currency": {"value_normalized": "CNY"},
        }
    }

    downgraded = _downgrade_failed_evidence_fields(original, ("price_or_range.lower",))

    assert downgraded["price_or_range"]["lower"]["value_normalized"] is None
    assert downgraded["price_or_range"]["upper"] == original["price_or_range"]["upper"]
    assert downgraded["price_or_range"]["currency"] == original["price_or_range"]["currency"]
