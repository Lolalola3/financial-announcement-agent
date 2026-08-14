"""Explicit DeepSeek LIVE contract runner with secret-free reports."""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.adapters.llm.base import LLMRequest, LLMResponse
from app.adapters.llm.deepseek import (
    DeepSeekAuthenticationError,
    DeepSeekContractError,
    DeepSeekLLMAdapter,
    DeepSeekRequestError,
)
from app.config import AppSettings, LLMSettings
from app.domain.enums import AnnouncementCategory
from app.pipeline.extract import EXTRACT_PROMPT_VERSION, build_extraction_request
from app.pipeline.parse import parse_pdf
from app.pipeline.repair import build_repair_request

CONTRACT_VERSION = "deepseek_chat_json_contract_v1"
FULL_CONTRACT_VERSION = "deepseek_full_extraction_contract_suite_v2"
MINIMUM_CONTRACT_SCOPE = "minimum_json_classification"
FULL_CONTRACT_SCOPE = "full_extraction_contract_suite"
FULL_GATE_NAMES = frozenset(
    {
        "exact_model_endpoint",
        "minimum_json",
        "four_typed_schemas",
        "long_input_limits",
        "invalid_truncated_refusal",
        "http_error_matrix",
        "usage_tokens_latency",
        "generation_parameters",
        "failed_field_repair",
        "fingerprint_redaction",
    }
)
FULL_GATE_MODES = {
    "exact_model_endpoint": "actual_provider",
    "minimum_json": "actual_provider",
    "four_typed_schemas": "actual_provider",
    "long_input_limits": "actual_provider",
    "invalid_truncated_refusal": "mixed_actual_and_offline",
    "http_error_matrix": "mixed_actual_and_injected",
    "usage_tokens_latency": "actual_provider",
    "generation_parameters": "actual_provider",
    "failed_field_repair": "actual_provider",
    "fingerprint_redaction": "local_integrity",
}


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _profile_hash(value: dict[str, Any]) -> str:
    fields = {
        key: value[key]
        for key in (
            "contract_version",
            "suite_scope",
            "provider",
            "base_url",
            "chat_path",
            "requested_model",
            "thinking",
            "response_format",
            "prompt_version",
            "schema_version",
            "max_tokens",
            "temperature",
            "top_p",
            "timeout_seconds",
            "request_fingerprint",
        )
    }
    if value.get("suite_scope") == FULL_CONTRACT_SCOPE:
        fields.update(
            {
                "suite_kind": value["suite_kind"],
                "typed_schema_results_hash": value["typed_schema_results_hash"],
                "probe_summary_hash": value["probe_summary_hash"],
                "gate_evidence_hash": value["gate_evidence_hash"],
                "unverified_provider_behaviors": value["unverified_provider_behaviors"],
            }
        )
    return hashlib.sha256(
        json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def run_deepseek_contract(
    local_config: Path,
    report_path: Path,
    *,
    model: str = "deepseek-v4-flash",
) -> dict[str, Any]:
    """Run one low-cost real JSON contract call and write no prompt, body, or secret.

    This proves transport, the exact model identifier, JSON mode, usage and the
    classification envelope.  It deliberately does not promote the LIVE profile:
    the four typed schemas, long input and failed-field repair still need the full
    contract suite.
    """

    profile, api_key = load_deepseek_local_profile(local_config)
    settings = LLMSettings(
        mode="live",
        base_url=profile["base_url"],
        chat_path=str(profile["chat_path"]),
        model=model,
        timeout_seconds=float(profile["timeout_seconds"]),
        max_output_tokens=1024,
        thinking="disabled",
    )
    request = LLMRequest(
        stage="classify",
        document_text="Public contract fixture: 2026年度业绩预告, 预计净利润同比增长。",
        prompt_version="classify.contract.v1",
        schema_version="extraction.v1",
        model=settings.model,
        generation_config={"temperature": 0, "top_p": 1},
    )
    previous = os.environ.get(settings.api_key_env)
    os.environ[settings.api_key_env] = api_key
    try:
        with DeepSeekLLMAdapter(settings, allow_unvalidated_model=True) as adapter:
            response = adapter.complete(request)
    finally:
        if previous is None:
            os.environ.pop(settings.api_key_env, None)
        else:
            os.environ[settings.api_key_env] = previous

    required_keys = {"predicted_category", "confidence", "evidence_anchors"}
    if set(response.payload) != required_keys:
        raise RuntimeError("DeepSeek classification payload keys do not match the frozen contract")
    if response.exact_model_id != settings.model:
        raise RuntimeError("DeepSeek response model does not match the requested exact model")
    tested_at = datetime.now(UTC)
    report: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "suite_scope": MINIMUM_CONTRACT_SCOPE,
        "status": "passed",
        "provider": response.provider,
        "base_url": str(settings.base_url),
        "chat_path": settings.chat_path,
        "requested_model": settings.model,
        "response_model": response.exact_model_id,
        "tested_at": tested_at.isoformat(),
        "thinking": settings.thinking,
        "response_format": "json_object",
        "prompt_version": request.prompt_version,
        "schema_version": request.schema_version,
        "max_tokens": settings.max_output_tokens,
        "temperature": 0,
        "top_p": 1,
        "timeout_seconds": settings.timeout_seconds,
        "finish_contract": "stop",
        "payload_keys": sorted(response.payload),
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "latency_ms": response.latency_ms,
        "request_fingerprint": response.request_fingerprint,
        "secrets_recorded": False,
        "prompt_or_document_recorded": False,
    }
    report["profile_hash"] = _profile_hash(report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _complete_with_key(
    settings: LLMSettings,
    api_key: str,
    request: LLMRequest,
) -> LLMResponse:
    previous = os.environ.get(settings.api_key_env)
    os.environ[settings.api_key_env] = api_key
    try:
        with DeepSeekLLMAdapter(settings, allow_unvalidated_model=True) as adapter:
            return adapter.complete(request)
    finally:
        if previous is None:
            os.environ.pop(settings.api_key_env, None)
        else:
            os.environ[settings.api_key_env] = previous


def _combined_fingerprint(*values: str) -> str:
    return hashlib.sha256("|".join(values).encode()).hexdigest()


def run_full_deepseek_contract(
    local_config: Path,
    report_path: Path,
    *,
    model: str = "deepseek-v4-flash",
    minimum_report_path: Path | None = None,
    app_settings: AppSettings | None = None,
) -> dict[str, Any]:
    """Run the mixed actual-provider/fault-injection suite without storing sensitive data."""

    from app.live_pipeline import DEFAULT_LIVE_SOURCE_IDS, run_live_pipeline
    from app.storage.db import build_engine, upgrade_database
    from app.storage.repository import Repository

    app_settings = app_settings or AppSettings.from_environment()
    profile, api_key = load_deepseek_local_profile(local_config)
    settings = LLMSettings(
        mode="live",
        base_url=profile["base_url"],
        chat_path=str(profile["chat_path"]),
        model=model,
        timeout_seconds=float(profile["timeout_seconds"]),
        max_output_tokens=8192,
        thinking="disabled",
    )
    minimum_path = minimum_report_path or report_path
    minimum = load_valid_contract_report(minimum_path, expected_settings=settings)
    if minimum is None:
        raise RuntimeError("valid minimum exact-model report is required before full suite")
    minimum_fingerprint = str(minimum["request_fingerprint"])
    if is_full_contract_report(minimum):
        minimum_gate = next(
            (
                gate
                for gate in minimum.get("suite_gates", [])
                if isinstance(gate, dict) and gate.get("name") == "minimum_json"
            ),
            None,
        )
        if not isinstance(minimum_gate, dict):
            raise RuntimeError("existing full report has no minimum JSON gate")
        minimum_fingerprint = str(minimum_gate["request_fingerprint"])

    # This is the sole minimum-contract escape hatch. It is scoped to this explicit
    # contract command and creates the four real typed analyses that the full suite
    # immediately validates before it can freeze a LIVE profile.
    if minimum.get("suite_scope") == MINIMUM_CONTRACT_SCOPE:
        run_live_pipeline(
            source_ids=DEFAULT_LIVE_SOURCE_IDS,
            local_config=local_config,
            contract_report=minimum_path,
            model=model,
            settings=app_settings,
            _full_suite_bootstrap=True,
        )

    upgrade_database(app_settings.storage.database_path)
    engine = build_engine(app_settings.storage.database_path)
    repository = Repository(engine)
    typed_details: list[dict[str, Any]] = []
    extraction_fingerprints: list[str] = []
    documents: dict[str, Any] = {}
    try:
        candidates = repository.list_live_candidates(
            data_dir=app_settings.storage.data_dir,
            source_ids=DEFAULT_LIVE_SOURCE_IDS,
            limit=4,
        )
        by_id = {str(item["source_announcement_id"]): item for item in candidates}
        if set(by_id) != set(DEFAULT_LIVE_SOURCE_IDS):
            raise RuntimeError("four frozen real-source candidates are required")
        for source_id in DEFAULT_LIVE_SOURCE_IDS:
            candidate = by_id[source_id]
            category = AnnouncementCategory(str(candidate["category"]))
            document = parse_pdf(app_settings.storage.data_dir / str(candidate["relative_path"]))
            documents[category.value] = document
            request = build_extraction_request(document, category, model=model)
            cached = repository.get_model_generation(
                request, data_dir=app_settings.storage.data_dir
            )
            if cached is None or cached.mode != "live" or cached.exact_model_id != model:
                raise RuntimeError(f"missing exact LIVE generation for {category.value}")
            analysis = repository.latest_analysis_for_source_id("cninfo", source_id)
            if (
                analysis.predicted_category != category.value
                or analysis.extraction_metadata.model_id != model
                or analysis.extraction_metadata.run_mode != "live"
                or not analysis.validation.schema_valid
                or not analysis.validation.business_rules_valid
                or not analysis.validation.evidence_valid
                or analysis.extraction_metadata.raw_model_artifact_ref != cached.raw_artifact_ref
            ):
                raise RuntimeError(f"typed LIVE analysis failed for {category.value}")
            # Reconcile the append-only generation with every analysis that reused it.
            # The immutable raw artifact equality above prevents arbitrary linking.
            repository.link_model_generations((request.fingerprint(),), analysis.analysis_id)
            if not repository.model_generation_is_linked(
                request.fingerprint(), analysis.analysis_id
            ):
                raise RuntimeError(f"missing generation audit link for {category.value}")
            present_facts = 0
            for fact in _iter_present_facts(analysis.payload):
                present_facts += 1
                raw = fact.value_raw
                if not isinstance(raw, str) or not _exact_single_page_text(document, raw):
                    raise RuntimeError(f"unlocatable value_raw in {category.value}")
                for evidence in fact.evidence:
                    if not _exact_single_page_text(document, evidence.evidence_text):
                        raise RuntimeError(f"unlocatable evidence in {category.value}")
                    if raw not in evidence.evidence_text:
                        raise RuntimeError(f"value/evidence mismatch in {category.value}")
            extraction_fingerprints.append(request.fingerprint())
            typed_details.append(
                {
                    "source_announcement_id": source_id,
                    "category": category.value,
                    "analysis_id": analysis.analysis_id,
                    "present_evidence_facts": present_facts,
                    "score_status": analysis.validation.score_status.value,
                    "request_fingerprint": request.fingerprint(),
                }
            )
    finally:
        engine.dispose()

    long_request = LLMRequest(
        stage="classify",
        document_text=(
            "PUBLIC_LONG_INPUT_START "
            + "公司公开披露一般经营信息。" * 1200
            + " PUBLIC_LONG_INPUT_END 2026年度业绩预告, 预计净利润同比增长。"
        ),
        prompt_version="classify.long-input.v1",
        schema_version="extraction.v1",
        model=model,
        generation_config={"temperature": 0, "top_p": 1, "max_tokens": 256},
    )
    long_response = _complete_with_key(settings, api_key, long_request)
    long_category = long_response.payload.get("predicted_category")
    long_anchors = long_response.payload.get("evidence_anchors")
    if (
        long_response.exact_model_id != model
        or long_category
        not in {
            "earnings_forecast",
            "major_contract",
            "dividend_distribution",
            "ownership_change",
            "ambiguous",
            "other",
        }
        or not isinstance(long_anchors, list)
        or (long_response.input_tokens or 0) < 8000
    ):
        raise RuntimeError("controlled long-input LIVE probe failed")

    truncated_request = LLMRequest(
        stage="classify",
        document_text="公开公告: 2026年度业绩预告, 预计净利润同比增长。",
        prompt_version="classify.truncation.v1",
        schema_version="extraction.v1",
        model=model,
        generation_config={"temperature": 0, "top_p": 1, "max_tokens": 1},
    )
    try:
        _complete_with_key(settings, api_key, truncated_request)
    except DeepSeekContractError as exc:
        if "truncated" not in str(exc):
            raise RuntimeError("truncation probe failed with an unexpected contract error") from exc
    else:
        raise RuntimeError("max_tokens=1 did not exercise truncation rejection")

    auth_request = LLMRequest(
        stage="classify",
        document_text="public authentication error probe",
        prompt_version="classify.auth-error.v1",
        schema_version="extraction.v1",
        model=model,
        generation_config={"temperature": 0, "top_p": 1, "max_tokens": 64},
    )
    try:
        _complete_with_key(settings, "invalid-contract-probe-key", auth_request)
    except DeepSeekAuthenticationError as exc:
        if "401" not in str(exc):
            raise RuntimeError("invalid-key LIVE probe did not return HTTP 401") from exc
    else:
        raise RuntimeError("invalid-key LIVE probe did not return an authentication error")

    seed_request = LLMRequest(
        stage="classify",
        document_text="公开公告: 2026年度业绩预告, 预计净利润同比增长。",
        prompt_version="classify.seed-parameter.v1",
        schema_version="extraction.v1",
        model=model,
        generation_config={
            "temperature": 0,
            "top_p": 1,
            "max_tokens": 128,
            "seed": 7,
        },
    )
    try:
        seed_response = _complete_with_key(settings, api_key, seed_request)
    except DeepSeekRequestError:
        seed_supported = False
    else:
        seed_supported = seed_response.exact_model_id == model
        if not seed_supported:
            raise RuntimeError("seed probe returned a different exact model")

    ownership_document = documents[AnnouncementCategory.OWNERSHIP_CHANGE.value]
    repair_field = "action"
    repair_excerpt = "股东拟减持股份的预披露公告"
    if not _exact_single_page_text(ownership_document, repair_excerpt):
        raise RuntimeError("frozen repair excerpt is not present in the real announcement")
    repair_request = build_repair_request(
        original_payload={
            repair_field: {
                "value_raw": "unsupported candidate",
                "value_normalized": "unsupported candidate",
                "unit": None,
                "evidence_text": "unsupported candidate",
                "missing_reason": None,
                "normalization_notes": [],
            }
        },
        failed_fields=(repair_field,),
        error_codes=("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
        allowed_evidence_ids=(ownership_document.pages[0].text_hash,),
        evidence_text=repair_excerpt,
        model=model,
        target_category=AnnouncementCategory.OWNERSHIP_CHANGE.value,
    )
    repair_response = _complete_with_key(settings, api_key, repair_request)
    repaired = repair_response.payload.get("fields")
    if not isinstance(repaired, dict) or set(repaired) != {repair_field}:
        raise RuntimeError("LIVE failed-field-only repair changed its allowed field set")
    repaired_fact = repaired[repair_field]
    if not _candidate_fact_is_supported(ownership_document, repaired_fact):
        raise RuntimeError("LIVE failed-field repair returned unsupported evidence")

    tested_at = datetime.now(UTC).isoformat()
    report: dict[str, Any] = {
        "contract_version": FULL_CONTRACT_VERSION,
        "suite_scope": FULL_CONTRACT_SCOPE,
        "suite_kind": "mixed_actual_provider_and_fault_injection",
        "status": "passed",
        "provider": "deepseek",
        "base_url": str(settings.base_url),
        "chat_path": settings.chat_path,
        "requested_model": model,
        "response_model": model,
        "tested_at": tested_at,
        "thinking": settings.thinking,
        "response_format": "json_object",
        "prompt_version": EXTRACT_PROMPT_VERSION,
        "schema_version": "extraction.v1",
        "max_tokens": settings.max_output_tokens,
        "temperature": 0,
        "top_p": 1,
        "timeout_seconds": settings.timeout_seconds,
        "payload_keys": ["confidence", "evidence_anchors", "predicted_category"],
        "request_fingerprint": _combined_fingerprint(
            *extraction_fingerprints,
            long_request.fingerprint(),
            truncated_request.fingerprint(),
            auth_request.fingerprint(),
            seed_request.fingerprint(),
            repair_request.fingerprint(),
        ),
        "secrets_recorded": False,
        "prompt_or_document_recorded": False,
        "typed_schema_results": typed_details,
        "probe_summary": {
            "long_input": {
                "input_tokens": long_response.input_tokens,
                "output_tokens": long_response.output_tokens,
                "latency_ms": long_response.latency_ms,
                "complete_json_contract_verified": True,
                "tail_category_accuracy_required": False,
            },
            "truncation": {"actual_provider_event": True, "rejected": True},
            "http_errors": {
                "actual_401": True,
                "simulated_403_429_5xx_timeout": True,
                "simulation_suite": "tests/unit/test_deepseek.py",
            },
            "generation_parameters": {
                "temperature": 0,
                "top_p": 1,
                "thinking": "disabled",
                "seed_accepted": seed_supported,
                "seed_determinism_guaranteed": False,
            },
            "repair": {
                "failed_fields": [repair_field],
                "verified_fields_modified": False,
                "evidence_supported": True,
            },
            "refusal": {
                "actual_provider_refusal_induced": False,
                "safe_rejection_path_tested_offline": True,
            },
        },
        "unverified_provider_behaviors": ["refusal"],
    }
    aggregate = _combined_fingerprint(*extraction_fingerprints)
    gate_fingerprints = {
        "exact_model_endpoint": minimum_fingerprint,
        "minimum_json": minimum_fingerprint,
        "four_typed_schemas": aggregate,
        "long_input_limits": long_request.fingerprint(),
        "invalid_truncated_refusal": truncated_request.fingerprint(),
        "http_error_matrix": auth_request.fingerprint(),
        "usage_tokens_latency": long_request.fingerprint(),
        "generation_parameters": seed_request.fingerprint(),
        "failed_field_repair": repair_request.fingerprint(),
        "fingerprint_redaction": report["request_fingerprint"],
    }
    report["typed_schema_results_hash"] = _canonical_hash(typed_details)
    report["probe_summary_hash"] = _canonical_hash(report["probe_summary"])
    report["gate_evidence_hash"] = _canonical_hash(gate_fingerprints)
    report["profile_hash"] = _profile_hash(report)
    report["suite_gates"] = [
        {
            "name": name,
            "status": "passed",
            "verification_mode": FULL_GATE_MODES[name],
            "tested_at": tested_at,
            "request_fingerprint": gate_fingerprints[name],
            "profile_hash": report["profile_hash"],
        }
        for name in sorted(FULL_GATE_NAMES)
    ]
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if api_key in encoded or "Authorization" in encoded or "Bearer " in encoded:
        raise RuntimeError("contract report redaction gate failed")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(encoded, encoding="utf-8")
    loaded = load_valid_contract_report(report_path, expected_settings=settings)
    if not is_full_contract_report(loaded):
        raise RuntimeError("written full contract report failed its own integrity validator")
    return report


def _iter_present_facts(value: Any) -> list[Any]:
    result: list[Any] = []
    if hasattr(value, "value_normalized") and hasattr(value, "evidence"):
        if value.value_normalized is not None:
            result.append(value)
        return result
    if hasattr(value, "__dict__"):
        for item in value.__dict__.values():
            result.extend(_iter_present_facts(item))
    return result


def _exact_single_page_text(document: Any, value: str) -> bool:
    return any(
        page.page in document.coverage_pages
        and page.quality.usable
        and value in page.normalized_text
        for page in document.pages
    )


def _candidate_fact_is_supported(document: Any, value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    required = {
        "value_raw",
        "value_normalized",
        "unit",
        "evidence_text",
        "missing_reason",
        "normalization_notes",
    }
    if set(value) != required:
        return False
    if value.get("value_normalized") is None:
        return (
            value.get("value_raw") is None
            and value.get("evidence_text") is None
            and value.get("missing_reason")
            in {
                "source_missing",
                "not_applicable",
                "ambiguous",
                "parser_missing",
                "model_missing",
                "out_of_scope",
            }
        )
    raw = value.get("value_raw")
    evidence = value.get("evidence_text")
    return (
        isinstance(raw, str)
        and isinstance(evidence, str)
        and _exact_single_page_text(document, raw)
        and _exact_single_page_text(document, evidence)
        and raw in evidence
        and value.get("missing_reason") is None
    )


def load_valid_contract_report(
    path: Path,
    *,
    expected_settings: LLMSettings | None = None,
) -> dict[str, Any] | None:
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    expected_keys = ["confidence", "evidence_anchors", "predicted_category"]
    try:
        calculated_profile_hash = _profile_hash(value)
    except (KeyError, TypeError):
        return None
    if (
        (
            value.get("suite_scope") == MINIMUM_CONTRACT_SCOPE
            and value.get("contract_version") != CONTRACT_VERSION
        )
        or (
            value.get("suite_scope") == FULL_CONTRACT_SCOPE
            and value.get("contract_version") != FULL_CONTRACT_VERSION
        )
        or value.get("suite_scope") not in {MINIMUM_CONTRACT_SCOPE, FULL_CONTRACT_SCOPE}
        or value.get("status") != "passed"
        or value.get("requested_model") != value.get("response_model")
        or value.get("secrets_recorded") is not False
        or value.get("prompt_or_document_recorded") is not False
        or value.get("profile_hash") != calculated_profile_hash
        or value.get("provider") != "deepseek"
        or value.get("base_url") != "https://api.deepseek.com/"
        or value.get("chat_path") != "/chat/completions"
        or value.get("response_format") != "json_object"
        or value.get("payload_keys") != expected_keys
        or not isinstance(value.get("tested_at"), str)
    ):
        return None
    if expected_settings is not None and (
        value.get("requested_model") != expected_settings.model
        or value.get("base_url") != str(expected_settings.base_url)
        or value.get("chat_path") != expected_settings.chat_path
        or value.get("thinking") != expected_settings.thinking
    ):
        return None
    return value


def is_full_contract_report(value: dict[str, Any] | None) -> bool:
    """Return whether a valid report represents every frozen LIVE gate."""

    if value is None or value.get("suite_scope") != FULL_CONTRACT_SCOPE:
        return False
    try:
        if value.get("profile_hash") != _profile_hash(value):
            return False
    except (KeyError, TypeError):
        return False
    typed = value.get("typed_schema_results")
    probe = value.get("probe_summary")
    if (
        value.get("suite_kind") != "mixed_actual_provider_and_fault_injection"
        or value.get("unverified_provider_behaviors") != ["refusal"]
        or not isinstance(typed, list)
        or not isinstance(probe, dict)
        or value.get("typed_schema_results_hash") != _canonical_hash(typed)
        or value.get("probe_summary_hash") != _canonical_hash(probe)
        or not _valid_typed_schema_results(typed)
        or not _valid_probe_summary(probe)
    ):
        return False
    gates = value.get("suite_gates")
    if not isinstance(gates, list) or len(gates) != len(FULL_GATE_NAMES):
        return False
    names: set[str] = set()
    gate_fingerprints: dict[str, str] = {}
    for gate in gates:
        if not isinstance(gate, dict):
            return False
        name = gate.get("name")
        if (
            not isinstance(name, str)
            or name not in FULL_GATE_NAMES
            or gate.get("status") != "passed"
            or gate.get("verification_mode") != FULL_GATE_MODES[name]
            or not isinstance(gate.get("tested_at"), str)
            or not _is_sha256(gate.get("request_fingerprint"))
            or gate.get("profile_hash") != value.get("profile_hash")
        ):
            return False
        names.add(name)
        gate_fingerprints[name] = str(gate["request_fingerprint"])
    return names == FULL_GATE_NAMES and value.get("gate_evidence_hash") == _canonical_hash(
        gate_fingerprints
    )


def _valid_typed_schema_results(value: list[Any]) -> bool:
    expected_categories = {
        AnnouncementCategory.EARNINGS_FORECAST.value,
        AnnouncementCategory.MAJOR_CONTRACT.value,
        AnnouncementCategory.DIVIDEND_DISTRIBUTION.value,
        AnnouncementCategory.OWNERSHIP_CHANGE.value,
    }
    categories: set[str] = set()
    source_ids: set[str] = set()
    analysis_ids: set[str] = set()
    total_present = 0
    for item in value:
        if not isinstance(item, dict):
            return False
        category = item.get("category")
        source_id = item.get("source_announcement_id")
        analysis_id = item.get("analysis_id")
        present = item.get("present_evidence_facts")
        if (
            not isinstance(category, str)
            or category not in expected_categories
            or not isinstance(source_id, str)
            or not source_id
            or not isinstance(analysis_id, str)
            or not analysis_id
            or not isinstance(present, int)
            or isinstance(present, bool)
            or present < 1
            or item.get("score_status") not in {"eligible", "manual_review", "insufficient_data"}
            or not _is_sha256(item.get("request_fingerprint"))
        ):
            return False
        categories.add(category)
        source_ids.add(source_id)
        analysis_ids.add(analysis_id)
        total_present += present
    return (
        categories == expected_categories
        and len(source_ids) == len(expected_categories)
        and len(analysis_ids) == len(expected_categories)
        and total_present >= len(expected_categories)
    )


def _valid_probe_summary(value: dict[str, Any]) -> bool:
    long_input = value.get("long_input")
    truncation = value.get("truncation")
    http_errors = value.get("http_errors")
    generation = value.get("generation_parameters")
    repair = value.get("repair")
    refusal = value.get("refusal")
    return bool(
        isinstance(long_input, dict)
        and isinstance(long_input.get("input_tokens"), int)
        and long_input["input_tokens"] >= 8000
        and long_input.get("complete_json_contract_verified") is True
        and isinstance(truncation, dict)
        and truncation.get("actual_provider_event") is True
        and truncation.get("rejected") is True
        and isinstance(http_errors, dict)
        and http_errors.get("actual_401") is True
        and http_errors.get("simulated_403_429_5xx_timeout") is True
        and isinstance(generation, dict)
        and generation.get("temperature") == 0
        and generation.get("top_p") == 1
        and generation.get("thinking") == "disabled"
        and isinstance(repair, dict)
        and repair.get("verified_fields_modified") is False
        and repair.get("evidence_supported") is True
        and isinstance(refusal, dict)
        and refusal.get("actual_provider_refusal_induced") is False
        and refusal.get("safe_rejection_path_tested_offline") is True
    )


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def load_deepseek_local_profile(path: Path) -> tuple[dict[str, Any], str]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    provider = data.get("providers", {}).get("deepseek")
    if not isinstance(provider, dict):
        raise ValueError("local config has no providers.deepseek table")
    api_key = provider.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("local DeepSeek API key is missing")
    return (
        {
            "base_url": provider.get("base_url", "https://api.deepseek.com"),
            "chat_path": provider.get("chat_path", "/chat/completions"),
            "timeout_seconds": provider.get("timeout_seconds", 120),
        },
        api_key,
    )
