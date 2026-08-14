from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from sqlalchemy import insert

from app.adapters.llm.audited import AuditedCachedLLMAdapter
from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.clock import utc_now
from app.storage.db import build_engine, upgrade_database
from app.storage.models import (
    AnalysisRun,
    Announcement,
    AnnouncementVersion,
    Artifact,
    Extraction,
)
from app.storage.repository import Repository


class CountingAdapter(LLMAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            request_fingerprint=request.fingerprint(),
            payload={"predicted_category": request.target_category, "payload": {}},
            provider="deepseek",
            exact_model_id=request.model,
            mode="live",
            input_tokens=10,
            output_tokens=5,
            latency_ms=20,
        )


def test_generation_is_append_only_and_reused_before_provider_call(tmp_path: Path) -> None:
    database = tmp_path / "cache.db"
    data_dir = tmp_path / "data"
    upgrade_database(database)
    engine = build_engine(database)
    repository = Repository(engine)
    request = LLMRequest(
        stage="extract",
        document_text="sensitive full announcement text",
        prompt_version="extract.evidence.v5",
        schema_version="extraction.v1",
        model="deepseek-v4-flash",
        generation_config={"temperature": 0, "top_p": 1},
        target_category="major_contract",
    )
    delegate = CountingAdapter()
    first = AuditedCachedLLMAdapter(delegate, repository=repository, data_dir=data_dir)
    second = AuditedCachedLLMAdapter(delegate, repository=repository, data_dir=data_dir)
    try:
        initial = first.complete(request)
        replayed = second.complete(request)
    finally:
        engine.dispose()

    assert delegate.calls == 1
    assert first.provider_calls == 1
    assert second.provider_calls == 0
    assert second.cache_hits == 1
    assert replayed.payload == initial.payload
    assert replayed.raw_artifact_ref
    assert "sensitive full announcement text" not in database.read_text(
        encoding="utf-8", errors="ignore"
    )


def test_reused_generation_links_to_each_analysis(tmp_path: Path) -> None:
    database = tmp_path / "links.db"
    data_dir = tmp_path / "data"
    upgrade_database(database)
    engine = build_engine(database)
    repository = Repository(engine)
    request = LLMRequest(
        stage="extract",
        document_text="public announcement",
        prompt_version="extract.evidence.v5",
        schema_version="extraction.v1",
        model="deepseek-v4-flash",
        generation_config={"temperature": 0},
        target_category="major_contract",
    )
    adapter = AuditedCachedLLMAdapter(CountingAdapter(), repository=repository, data_dir=data_dir)
    adapter.complete(request)
    now = utc_now()
    run_id = str(uuid4())
    announcement_id = str(uuid4())
    version_id = str(uuid4())
    artifact_id = str(uuid4())
    extraction_ids = (str(uuid4()), str(uuid4()))
    with engine.begin() as connection:
        connection.execute(
            insert(Announcement).values(
                id=announcement_id,
                source="fixture",
                source_announcement_id="one",
                issuer_code="000001",
                latest_version_id=None,
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            insert(Artifact).values(
                id=artifact_id,
                kind="raw_pdf",
                sha256="a" * 64,
                relative_path="objects/a.pdf",
                byte_size=1,
                mime_type="application/pdf",
                created_at=now,
            )
        )
        connection.execute(
            insert(AnnouncementVersion).values(
                id=version_id,
                announcement_id=announcement_id,
                content_sha256="a" * 64,
                pdf_artifact_id=artifact_id,
                source_url="https://example.test/one",
                pdf_url="https://example.test/one.pdf",
                published_at=now,
                revision_group_id=None,
                revision_relation="none",
                supersedes_version_id=None,
                created_at=now,
            )
        )
        connection.execute(
            insert(AnalysisRun).values(
                id=run_id,
                trace_id=str(uuid4()),
                mode="live",
                status="completed",
                config_hash="b" * 64,
                started_at=now,
                completed_at=now,
            )
        )
        for extraction_id in extraction_ids:
            connection.execute(
                insert(Extraction).values(
                    id=extraction_id,
                    announcement_version_id=version_id,
                    run_id=run_id,
                    schema_version="extraction.v1",
                    category="major_contract",
                    payload_json="{}",
                    validation_json="{}",
                    metadata_json="{}",
                    parent_extraction_id=None,
                    source_kind="model",
                    created_at=now,
                )
            )
    try:
        for extraction_id in extraction_ids:
            repository.link_model_generations((request.fingerprint(),), extraction_id)
            repository.link_model_generations((request.fingerprint(),), extraction_id)
            assert repository.model_generation_is_linked(request.fingerprint(), extraction_id)
    finally:
        engine.dispose()
