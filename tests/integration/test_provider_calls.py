from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.adapters.llm.base import LLMRequest, LLMResponse
from app.storage.db import build_engine, upgrade_database
from app.storage.models import ProviderCall
from app.storage.repository import Repository


def test_identical_logical_input_can_record_three_distinct_provider_calls(
    tmp_path: Path,
) -> None:
    database = tmp_path / "provider-calls.sqlite3"
    upgrade_database(database)
    engine = build_engine(database)
    request = LLMRequest(
        stage="extract",
        document_text="公开公告",
        prompt_version="extract.evidence.v7",
        schema_version="extraction.v2",
        model="deepseek-v4-flash",
        generation_config={"temperature": 0},
        target_category="major_contract",
    )
    response = LLMResponse(
        request_fingerprint=request.fingerprint(),
        payload={"predicted_category": "major_contract", "payload": {}},
        provider="deepseek",
        exact_model_id="deepseek-v4-flash",
        mode="live",
        input_tokens=10,
        output_tokens=2,
        latency_ms=5,
    )
    logical_hash = hashlib.sha256(b"same-input").hexdigest()
    try:
        repository = Repository(engine)
        execution_id = repository.start_run("live", hashlib.sha256(b"config").hexdigest())
        ids = {
            repository.record_provider_call(
                experiment_id="stability-v1",
                execution_id=execution_id,
                logical_input_hash=logical_hash,
                request=request,
                response=response,
                data_dir=tmp_path,
            )
            for _ in range(3)
        }
        with engine.connect() as connection:
            count = connection.execute(select(func.count()).select_from(ProviderCall)).scalar_one()
            executions = set(connection.execute(select(ProviderCall.execution_id)).scalars())
    finally:
        engine.dispose()
    assert len(ids) == 3
    assert count == 3
    assert executions == {execution_id}


def test_provider_call_rejects_unknown_experiment_execution(tmp_path: Path) -> None:
    database = tmp_path / "unknown-execution.sqlite3"
    upgrade_database(database)
    engine = build_engine(database)
    request = LLMRequest(
        stage="extract",
        document_text="public announcement",
        prompt_version="extract.evidence.v7",
        schema_version="extraction.v2",
        model="deepseek-v4-flash",
        generation_config={"temperature": 0},
        target_category="major_contract",
    )
    response = LLMResponse(
        request_fingerprint=request.fingerprint(),
        payload={"predicted_category": "major_contract", "payload": {}},
        provider="deepseek",
        exact_model_id="deepseek-v4-flash",
        mode="live",
    )
    try:
        with pytest.raises(ValueError, match="analysis run"):
            Repository(engine).record_provider_call(
                experiment_id="stability-v1",
                execution_id="missing-run",
                logical_input_hash=hashlib.sha256(b"same-input").hexdigest(),
                request=request,
                response=response,
                data_dir=tmp_path,
            )
    finally:
        engine.dispose()
