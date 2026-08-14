from __future__ import annotations

import json
from pathlib import Path

from app.config import LLMSettings
from app.live_llm import (
    CONTRACT_VERSION,
    FULL_CONTRACT_SCOPE,
    FULL_CONTRACT_VERSION,
    FULL_GATE_MODES,
    FULL_GATE_NAMES,
    MINIMUM_CONTRACT_SCOPE,
    _canonical_hash,
    _profile_hash,
    is_full_contract_report,
    load_valid_contract_report,
)


def _report() -> dict[str, object]:
    value: dict[str, object] = {
        "contract_version": CONTRACT_VERSION,
        "suite_scope": MINIMUM_CONTRACT_SCOPE,
        "status": "passed",
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/",
        "chat_path": "/chat/completions",
        "requested_model": "deepseek-v4-flash",
        "response_model": "deepseek-v4-flash",
        "tested_at": "2026-08-12T00:00:00+00:00",
        "thinking": "disabled",
        "response_format": "json_object",
        "prompt_version": "classify.contract.v1",
        "schema_version": "extraction.v1",
        "max_tokens": 1024,
        "temperature": 0,
        "top_p": 1,
        "timeout_seconds": 120.0,
        "secrets_recorded": False,
        "prompt_or_document_recorded": False,
        "payload_keys": ["confidence", "evidence_anchors", "predicted_category"],
        "request_fingerprint": "b" * 64,
    }
    value["profile_hash"] = _profile_hash(value)
    return value


def test_contract_report_integrity_is_checked(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    report = _report()
    path.write_text(json.dumps(report), encoding="utf-8")
    assert load_valid_contract_report(path) == report
    assert load_valid_contract_report(path, expected_settings=LLMSettings()) == report
    assert not is_full_contract_report(report)

    report["requested_model"] = "tampered-model"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert load_valid_contract_report(path) is None


def test_contract_report_must_match_current_settings(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    report = _report()
    path.write_text(json.dumps(report), encoding="utf-8")
    assert (
        load_valid_contract_report(
            path,
            expected_settings=LLMSettings(model="deepseek-v4-pro"),
        )
        is None
    )


def test_contract_report_rejects_secret_or_prompt_recording(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    report = _report()
    report["secrets_recorded"] = True
    report["profile_hash"] = _profile_hash(report)
    path.write_text(json.dumps(report), encoding="utf-8")
    assert load_valid_contract_report(path) is None


def test_full_scope_without_each_independent_gate_cannot_unlock_live_profile() -> None:
    report = _report()
    report["suite_scope"] = FULL_CONTRACT_SCOPE
    report["contract_version"] = FULL_CONTRACT_VERSION
    categories = (
        "earnings_forecast",
        "major_contract",
        "dividend_distribution",
        "ownership_change",
    )
    report["suite_kind"] = "mixed_actual_provider_and_fault_injection"
    report["unverified_provider_behaviors"] = ["refusal"]
    report["typed_schema_results"] = [
        {
            "source_announcement_id": str(index),
            "category": category,
            "analysis_id": f"analysis-{index}",
            "present_evidence_facts": 1,
            "score_status": "manual_review",
            "request_fingerprint": chr(97 + index) * 64,
        }
        for index, category in enumerate(categories)
    ]
    report["probe_summary"] = {
        "long_input": {
            "input_tokens": 8000,
            "complete_json_contract_verified": True,
        },
        "truncation": {"actual_provider_event": True, "rejected": True},
        "http_errors": {
            "actual_401": True,
            "simulated_403_429_5xx_timeout": True,
        },
        "generation_parameters": {
            "temperature": 0,
            "top_p": 1,
            "thinking": "disabled",
        },
        "repair": {
            "verified_fields_modified": False,
            "evidence_supported": True,
        },
        "refusal": {
            "actual_provider_refusal_induced": False,
            "safe_rejection_path_tested_offline": True,
        },
    }
    report["typed_schema_results_hash"] = _canonical_hash(report["typed_schema_results"])
    report["probe_summary_hash"] = _canonical_hash(report["probe_summary"])
    digest = "a" * 64
    gate_fingerprints = {name: digest for name in FULL_GATE_NAMES}
    report["gate_evidence_hash"] = _canonical_hash(gate_fingerprints)
    report["profile_hash"] = _profile_hash(report)
    assert not is_full_contract_report(report)

    report["suite_gates"] = [
        {
            "name": name,
            "status": "passed",
            "verification_mode": FULL_GATE_MODES[name],
            "tested_at": "2026-08-12T00:00:00+00:00",
            "request_fingerprint": digest,
            "profile_hash": report["profile_hash"],
        }
        for name in sorted(FULL_GATE_NAMES)
    ]
    assert is_full_contract_report(report)

    report["suite_gates"][0]["status"] = "failed"  # type: ignore[index]
    assert not is_full_contract_report(report)


def test_full_report_binds_typed_results_and_probe_summary() -> None:
    report = _report()
    report["suite_scope"] = FULL_CONTRACT_SCOPE
    report["contract_version"] = FULL_CONTRACT_VERSION
    report["suite_kind"] = "mixed_actual_provider_and_fault_injection"
    report["unverified_provider_behaviors"] = ["refusal"]
    report["typed_schema_results"] = []
    report["probe_summary"] = {}
    report["typed_schema_results_hash"] = _canonical_hash([])
    report["probe_summary_hash"] = _canonical_hash({})
    report["gate_evidence_hash"] = _canonical_hash({})
    report["profile_hash"] = _profile_hash(report)

    assert not is_full_contract_report(report)


def test_contract_report_with_missing_hashed_field_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    report = _report()
    del report["provider"]
    path.write_text(json.dumps(report), encoding="utf-8")
    assert load_valid_contract_report(path) is None
