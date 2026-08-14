from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.domain.enums import AnnouncementCategory
from app.formal_evaluation import (
    ExperimentNoCacheAuditedAdapter,
    FrozenNoCacheAuditedAdapter,
    HistoricalGenerationForbidden,
    SplitIdentity,
    _build_summary,
    _failure_prediction,
    _ProviderCallBudget,
    _record_telemetry,
    _validate_experiment_mode,
    load_split_identities,
)
from app.quality_evaluation import RunMetadata

SHA_A = "a" * 64
SHA_B = "b" * 64


class StubDelegate(LLMAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            request_fingerprint=request.fingerprint(),
            payload={"predicted_category": "earnings_forecast", "payload": {}},
            provider="deepseek",
            exact_model_id=request.model,
            mode="live",
            input_tokens=12,
            output_tokens=7,
            latency_ms=9,
        )


class StubRepository:
    def __init__(self) -> None:
        self.persisted: list[tuple[LLMRequest, LLMResponse, Path]] = []

    def persist_model_generation(
        self,
        request: LLMRequest,
        response: LLMResponse,
        *,
        data_dir: Path,
    ) -> LLMResponse:
        self.persisted.append((request, response, data_dir))
        return response.model_copy(update={"raw_artifact_ref": "raw/model/aa/value.json"})

    def record_provider_call(
        self,
        *,
        experiment_id: str,
        execution_id: str | None,
        logical_input_hash: str,
        request: LLMRequest,
        response: LLMResponse,
        data_dir: Path,
    ) -> str:
        self.persisted.append((request, response, data_dir))
        return f"call-{len(self.persisted)}"


def _request() -> LLMRequest:
    return LLMRequest(
        stage="extract",
        document_text="public announcement",
        prompt_version="extract.evidence.v5",
        schema_version="extraction.v1",
        model="deepseek-v4-flash",
        generation_config={"temperature": 0, "top_p": 1},
        target_category="earnings_forecast",
    )


def _run() -> RunMetadata:
    return RunMetadata(
        run_id="formal-run",
        provider="deepseek",
        model_id="deepseek-v4-flash",
        tested_at=datetime(2026, 8, 12, tzinfo=UTC),
        run_mode="live",
        prompt_version="extract.evidence.v5",
        system_prompt_hash=SHA_A,
        schema_version="extraction.v1",
        schema_hash=SHA_A,
        rubric_version="rubric_v1",
        rubric_hash=SHA_B,
        dataset_version="ai-prelabel-v1",
    )


def test_split_loader_reads_only_identity_and_hash(tmp_path: Path) -> None:
    path = tmp_path / "split.json"
    path.write_text(
        json.dumps(
            {
                "frozen_test": [
                    {
                        "record_id": "one",
                        "content_sha256": SHA_A,
                        "gold_category": "poison-category",
                        "fields": {"poison": "must never enter runner"},
                        "rubric_components": {"poison": 100},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    identities = load_split_identities(path, split="frozen_test")

    assert [item.model_dump() for item in identities] == [
        {"record_id": "one", "content_sha256": SHA_A}
    ]


def test_frozen_adapter_fails_closed_before_provider_on_history(tmp_path: Path) -> None:
    delegate = StubDelegate()
    repository = StubRepository()
    adapter = FrozenNoCacheAuditedAdapter(
        delegate,
        repository=repository,  # type: ignore[arg-type]
        data_dir=tmp_path,
        history_probe=lambda _fingerprint: True,
    )

    with pytest.raises(HistoricalGenerationForbidden):
        adapter.complete(_request())

    assert delegate.calls == 0
    assert not repository.persisted
    assert adapter.telemetry_since(0)[0].status == "blocked_history"


def test_frozen_adapter_persists_new_success_without_cache(tmp_path: Path) -> None:
    delegate = StubDelegate()
    repository = StubRepository()
    adapter = FrozenNoCacheAuditedAdapter(
        delegate,
        repository=repository,  # type: ignore[arg-type]
        data_dir=tmp_path,
        history_probe=lambda _fingerprint: False,
    )

    response = adapter.complete(_request())

    assert delegate.calls == 1
    assert len(repository.persisted) == 1
    assert response.raw_artifact_ref == "raw/model/aa/value.json"
    assert adapter.telemetry_since(0)[0].provider_called is True


def test_dev_experiment_forces_fresh_calls_and_stops_at_budget(tmp_path: Path) -> None:
    delegate = StubDelegate()
    repository = StubRepository()
    budget = _ProviderCallBudget(2)
    adapter = ExperimentNoCacheAuditedAdapter(
        delegate,
        repository=repository,  # type: ignore[arg-type]
        data_dir=tmp_path,
        experiment_id="model-v4-pro-dev",
        execution_id="formal-run",
        logical_input_hash=SHA_A,
        can_start_call=budget.can_start,
        on_response=budget.succeeded,
        on_failure=budget.failed,
    )

    adapter.complete(_request())
    adapter.complete(_request())
    with pytest.raises(RuntimeError, match="EXPERIMENT_BUDGET_STOPPED"):
        adapter.complete(_request())

    assert delegate.calls == 2
    assert budget.used == 2
    assert len(repository.persisted) == 2


def test_history_bypass_is_dev_only_and_requires_a_bounded_audit_id() -> None:
    _validate_experiment_mode("dev", "model-v4-pro-dev", 20, 20)

    with pytest.raises(ValueError, match="restricted to dev"):
        _validate_experiment_mode("frozen_test", "model-v4-pro-dev", 20, 20)
    with pytest.raises(ValueError, match="lowercase audit identifier"):
        _validate_experiment_mode("dev", "Bad Model", 20, 20)
    with pytest.raises(ValueError, match="at least one call"):
        _validate_experiment_mode("dev", "model-v4-pro-dev", 19, 20)


def test_all_failures_stay_in_prediction_denominator(tmp_path: Path) -> None:
    run = _run()
    predictions = [
        _failure_prediction(
            identity,
            run,
            category=AnnouncementCategory.AMBIGUOUS,
            error_code="LLM_TRANSPORT_FAILED",
        )
        for identity in (
            SplitIdentity(record_id="one", content_sha256=SHA_A),
            SplitIdentity(record_id="two", content_sha256=SHA_B),
        )
    ]
    rows = [
        _record_telemetry(
            prediction.record_id,
            category=AnnouncementCategory.AMBIGUOUS,
            status="failed",
            error_code="LLM_TRANSPORT_FAILED",
            events=(),
            total_latency_ms=1,
        )
        for prediction in predictions
    ]

    summary = _build_summary("frozen_test", run, tmp_path / "predictions.jsonl", rows)

    assert len(predictions) == 2
    assert summary.record_count == 2
    assert summary.failed == 2
    assert all(item.analysis == {"predicted_category": "ambiguous"} for item in predictions)
