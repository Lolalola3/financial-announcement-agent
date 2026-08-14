"""Short-transaction repository for idempotent pipeline persistence."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import Engine, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.adapters.llm.base import LLMRequest, LLMResponse
from app.clock import utc_now
from app.domain.enums import AnnouncementCategory
from app.domain.extraction import AnalysisOutput, analysis_output_adapter
from app.domain.rubric_proposal import RubricProposalValidation
from app.domain.scoring import ScoreArtifact
from app.pipeline.manifest import CoverageManifest
from app.pipeline.parse import ParsedDocument
from app.storage.models import (
    AnalysisRun,
    Announcement,
    AnnouncementVersion,
    Artifact,
    ChunkGeneration,
    Document,
    EvidenceRecord,
    Extraction,
    GenerationExtractionLink,
    Page,
    ProviderCall,
    Review,
    RubricProposalRecord,
    ScoreRecord,
    StageEvent,
)


class StoredResult:
    def __init__(self, analysis: AnalysisOutput, score: ScoreArtifact) -> None:
        self.analysis = analysis
        self.score = score


class Repository:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def start_run(self, mode: str, config_hash: str) -> str:
        run_id = str(uuid4())
        now = utc_now()
        with self.engine.begin() as connection:
            connection.execute(
                insert(AnalysisRun).values(
                    id=run_id,
                    trace_id=str(uuid4()),
                    mode=mode,
                    status="running",
                    config_hash=config_hash,
                    started_at=now,
                    completed_at=None,
                )
            )
        return run_id

    def record_provider_call(
        self,
        *,
        experiment_id: str,
        execution_id: str | None = None,
        logical_input_hash: str,
        request: LLMRequest,
        response: LLMResponse,
        data_dir: Path,
        status: str = "succeeded",
    ) -> str:
        """Record one real no-cache call without weakening generation-cache uniqueness."""

        self._validate_experiment_execution(execution_id)
        if response.request_fingerprint != request.fingerprint():
            raise ValueError("provider response fingerprint does not match request")
        encoded = json.dumps(
            response.payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        payload_hash = hashlib.sha256(encoded).hexdigest()
        relative_path = Path("raw") / "model" / payload_hash[:2] / f"{payload_hash}.json"
        # The experiment path is still append-only and stores only normalized response JSON.
        # Prompt text, source document text, headers, cookies and credentials are excluded.
        destination = data_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            partial = destination.with_name(f".{destination.name}.{uuid4().hex}.partial")
            try:
                with partial.open("xb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(partial, destination)
            finally:
                partial.unlink(missing_ok=True)
        provider_call_id = str(uuid4())
        with self.engine.begin() as connection:
            artifact_id = connection.execute(
                select(Artifact.id).where(Artifact.sha256 == payload_hash)
            ).scalar_one_or_none()
            if artifact_id is None:
                artifact_id = str(uuid4())
                connection.execute(
                    insert(Artifact).values(
                        id=artifact_id,
                        kind="model_response",
                        sha256=payload_hash,
                        relative_path=str(relative_path),
                        byte_size=len(encoded),
                        mime_type="application/json",
                        created_at=utc_now(),
                    )
                )
            connection.execute(
                insert(ProviderCall).values(
                    id=provider_call_id,
                    experiment_id=experiment_id,
                    execution_id=execution_id,
                    logical_input_hash=logical_input_hash,
                    request_fingerprint=request.fingerprint(),
                    stage=request.stage,
                    provider=response.provider,
                    model_id=response.exact_model_id,
                    status=status,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    latency_ms=response.latency_ms,
                    response_artifact_id=artifact_id,
                    created_at=utc_now(),
                )
            )
        return provider_call_id

    def record_provider_call_failure(
        self,
        *,
        experiment_id: str,
        execution_id: str | None = None,
        logical_input_hash: str,
        request: LLMRequest,
        provider: str,
        model_id: str,
        latency_ms: int,
        status: str = "failed",
    ) -> str:
        """Append a secret-safe failed call even though no response artifact exists."""

        self._validate_experiment_execution(execution_id)
        provider_call_id = str(uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                insert(ProviderCall).values(
                    id=provider_call_id,
                    experiment_id=experiment_id,
                    execution_id=execution_id,
                    logical_input_hash=logical_input_hash,
                    request_fingerprint=request.fingerprint(),
                    stage=request.stage,
                    provider=provider,
                    model_id=model_id,
                    status=status,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=latency_ms,
                    response_artifact_id=None,
                    created_at=utc_now(),
                )
            )
        return provider_call_id

    def _validate_experiment_execution(self, execution_id: str | None) -> None:
        if execution_id is None:
            return
        with self.engine.connect() as connection:
            exists = connection.execute(
                select(AnalysisRun.id).where(AnalysisRun.id == execution_id)
            ).scalar_one_or_none()
        if exists is None:
            raise ValueError("provider call execution_id does not reference an analysis run")

    def finish_run(self, run_id: str, status: str = "completed") -> None:
        with self.engine.begin() as connection:
            connection.execute(
                update(AnalysisRun)
                .where(AnalysisRun.id == run_id)
                .values(status=status, completed_at=utc_now())
            )

    def record_rubric_proposal(
        self,
        *,
        extraction_id: str,
        provider_call_id: str,
        validation: RubricProposalValidation,
        rubric_version: str,
    ) -> str:
        encoded = validation.model_dump_json()
        validation_hash = hashlib.sha256(encoded.encode()).hexdigest()
        proposal_id = str(uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                insert(RubricProposalRecord).values(
                    id=proposal_id,
                    extraction_id=extraction_id,
                    provider_call_id=provider_call_id,
                    proposal_version="rubric_proposal.v1",
                    rubric_version=rubric_version,
                    accepted=validation.accepted,
                    validation_json=encoded,
                    validation_hash=validation_hash,
                    created_at=utc_now(),
                )
            )
        return proposal_id

    def latest_pdf_registration(
        self, source: str, source_announcement_id: str
    ) -> dict[str, Any] | None:
        """Return the latest immutable PDF registration for source-level resume."""

        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(
                        AnnouncementVersion.id.label("version_id"),
                        AnnouncementVersion.content_sha256,
                        AnnouncementVersion.pdf_url,
                        Artifact.relative_path,
                    )
                    .select_from(Announcement)
                    .join(
                        AnnouncementVersion,
                        AnnouncementVersion.id == Announcement.latest_version_id,
                    )
                    .join(Artifact, Artifact.id == AnnouncementVersion.pdf_artifact_id)
                    .where(
                        Announcement.source == source,
                        Announcement.source_announcement_id == source_announcement_id,
                    )
                    .limit(1)
                )
                .mappings()
                .first()
            )
            return dict(row) if row is not None else None

    def register_pdf_version(
        self,
        *,
        source: str,
        source_announcement_id: str,
        issuer_code: str,
        source_url: str,
        pdf_url: str,
        content_sha256: str,
        pdf_path: Path,
        published_at: datetime,
    ) -> tuple[str, bool]:
        """Return immutable version id and whether a new physical version was inserted."""

        now = utc_now()
        with self.engine.begin() as connection:
            announcement_row = (
                connection.execute(
                    select(Announcement).where(
                        Announcement.source == source,
                        Announcement.source_announcement_id == source_announcement_id,
                    )
                )
                .mappings()
                .first()
            )
            if announcement_row is None:
                announcement_id = str(uuid4())
                connection.execute(
                    insert(Announcement).values(
                        id=announcement_id,
                        source=source,
                        source_announcement_id=source_announcement_id,
                        issuer_code=issuer_code,
                        latest_version_id=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                announcement_id = str(announcement_row["id"])
            existing = (
                connection.execute(
                    select(AnnouncementVersion).where(
                        AnnouncementVersion.announcement_id == announcement_id,
                        AnnouncementVersion.content_sha256 == content_sha256,
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return str(existing["id"]), False
            artifact_row = (
                connection.execute(select(Artifact).where(Artifact.sha256 == content_sha256))
                .mappings()
                .first()
            )
            if artifact_row is None:
                artifact_id = str(uuid4())
                connection.execute(
                    insert(Artifact).values(
                        id=artifact_id,
                        kind="pdf",
                        sha256=content_sha256,
                        relative_path=str(
                            Path("cas") / "sha256" / content_sha256[:2] / f"{content_sha256}.pdf"
                        ),
                        byte_size=pdf_path.stat().st_size,
                        mime_type="application/pdf",
                        created_at=now,
                    )
                )
            else:
                artifact_id = str(artifact_row["id"])
            version_id = str(uuid4())
            connection.execute(
                insert(AnnouncementVersion).values(
                    id=version_id,
                    announcement_id=announcement_id,
                    content_sha256=content_sha256,
                    pdf_artifact_id=artifact_id,
                    source_url=source_url,
                    pdf_url=pdf_url,
                    published_at=published_at,
                    revision_relation="none",
                    created_at=now,
                )
            )
            connection.execute(
                update(Announcement)
                .where(Announcement.id == announcement_id)
                .values(latest_version_id=version_id, updated_at=now)
            )
            return version_id, True

    def get_result(
        self,
        announcement_version_id: str,
        *,
        cache_key: str | None = None,
    ) -> StoredResult | None:
        with self.engine.connect() as connection:
            if cache_key is not None:
                cached_run_id = connection.execute(
                    select(StageEvent.run_id).where(
                        StageEvent.announcement_version_id == announcement_version_id,
                        StageEvent.stage == "completed",
                        StageEvent.status == "succeeded",
                        StageEvent.input_hash == cache_key,
                    )
                ).scalar_one_or_none()
                if cached_run_id is None:
                    return None
            extraction_query = select(Extraction).where(
                Extraction.announcement_version_id == announcement_version_id
            )
            if cache_key is not None:
                extraction_query = extraction_query.where(Extraction.run_id == cached_run_id)
            extraction = (
                connection.execute(extraction_query.order_by(Extraction.created_at.desc()).limit(1))
                .mappings()
                .first()
            )
            if extraction is None:
                return None
            score = (
                connection.execute(
                    select(ScoreRecord).where(ScoreRecord.extraction_id == extraction["id"])
                )
                .mappings()
                .first()
            )
            if score is None:
                return None
            analysis = analysis_output_adapter.validate_json(str(extraction["payload_json"]))
            score_artifact = ScoreArtifact.model_validate_json(str(score["artifact_json"]))
            return StoredResult(analysis, score_artifact)

    def get_model_generation(
        self,
        request: LLMRequest,
        *,
        data_dir: Path,
    ) -> LLMResponse | None:
        """Load an immutable, redacted model payload by the complete request fingerprint."""

        fingerprint = request.fingerprint()
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(
                        ChunkGeneration.mode,
                        ChunkGeneration.model_id,
                        ChunkGeneration.prompt_version,
                        ChunkGeneration.schema_version,
                        ChunkGeneration.generation_config_hash,
                        ChunkGeneration.input_hash,
                        ChunkGeneration.usage_json,
                        Artifact.relative_path,
                        Artifact.sha256,
                    )
                    .join(Artifact, Artifact.id == ChunkGeneration.response_artifact_id)
                    .where(ChunkGeneration.request_fingerprint == fingerprint)
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        generation_hash = hashlib.sha256(
            json.dumps(
                request.generation_config,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        input_hash = hashlib.sha256(request.document_text.encode()).hexdigest()
        if (
            str(row["model_id"]) != request.model
            or str(row["prompt_version"]) != request.prompt_version
            or str(row["schema_version"]) != request.schema_version
            or str(row["generation_config_hash"]) != generation_hash
            or str(row["input_hash"]) != input_hash
        ):
            return None
        artifact_path = data_dir / str(row["relative_path"])
        try:
            encoded = artifact_path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(encoded).hexdigest() != str(row["sha256"]):
            return None
        try:
            payload: object = json.loads(encoded)
            usage: object = json.loads(str(row["usage_json"]))
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not isinstance(usage, dict):
            return None
        try:
            return LLMResponse(
                request_fingerprint=fingerprint,
                payload=payload,
                provider=str(usage["provider"]),
                exact_model_id=str(row["model_id"]),
                mode=cast(Any, str(row["mode"])),
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                latency_ms=int(usage.get("latency_ms", 0)),
                raw_artifact_ref=str(row["relative_path"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def persist_model_generation(
        self,
        request: LLMRequest,
        response: LLMResponse,
        *,
        data_dir: Path,
    ) -> LLMResponse:
        """Persist only normalized JSON payload and non-sensitive call metadata."""

        fingerprint = request.fingerprint()
        if response.request_fingerprint != fingerprint:
            raise ValueError("model response fingerprint does not match its request")
        encoded = json.dumps(
            response.payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        payload_hash = hashlib.sha256(encoded).hexdigest()
        relative_path = Path("raw") / "model" / payload_hash[:2] / f"{payload_hash}.json"
        destination = data_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            partial = destination.with_name(f".{destination.name}.{uuid4().hex}.partial")
            try:
                with partial.open("xb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(partial, destination)
            finally:
                partial.unlink(missing_ok=True)
        now = utc_now()
        generation_hash = hashlib.sha256(
            json.dumps(
                request.generation_config,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        input_hash = hashlib.sha256(request.document_text.encode()).hexdigest()
        usage_json = json.dumps(
            {
                "provider": response.provider,
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "latency_ms": response.latency_ms,
            },
            sort_keys=True,
        )
        try:
            with self.engine.begin() as connection:
                artifact_id = connection.execute(
                    select(Artifact.id).where(Artifact.sha256 == payload_hash)
                ).scalar_one_or_none()
                if artifact_id is None:
                    artifact_id = str(uuid4())
                    connection.execute(
                        insert(Artifact).values(
                            id=artifact_id,
                            kind="model_response",
                            sha256=payload_hash,
                            relative_path=str(relative_path),
                            byte_size=len(encoded),
                            mime_type="application/json",
                            created_at=now,
                        )
                    )
                connection.execute(
                    insert(ChunkGeneration).values(
                        id=str(uuid4()),
                        extraction_id=None,
                        request_fingerprint=fingerprint,
                        mode=response.mode,
                        model_id=response.exact_model_id,
                        prompt_version=request.prompt_version,
                        schema_version=request.schema_version,
                        generation_config_hash=generation_hash,
                        input_hash=input_hash,
                        response_artifact_id=artifact_id,
                        usage_json=usage_json,
                        created_at=now,
                    )
                )
        except IntegrityError:
            cached = self.get_model_generation(request, data_dir=data_dir)
            if cached is None:
                raise
            return cached
        return response.model_copy(update={"raw_artifact_ref": str(relative_path)})

    def link_model_generations(
        self,
        request_fingerprints: tuple[str, ...],
        extraction_id: str,
    ) -> None:
        if not request_fingerprints:
            return
        with self.engine.begin() as connection:
            generations = connection.execute(
                select(ChunkGeneration.id, ChunkGeneration.request_fingerprint).where(
                    ChunkGeneration.request_fingerprint.in_(request_fingerprints)
                )
            ).all()
            existing = {
                str(item)
                for item in connection.execute(
                    select(GenerationExtractionLink.generation_id).where(
                        GenerationExtractionLink.extraction_id == extraction_id,
                        GenerationExtractionLink.generation_id.in_(
                            [str(row.id) for row in generations]
                        ),
                    )
                ).scalars()
            }
            now = utc_now()
            for generation in generations:
                generation_id = str(generation.id)
                if generation_id not in existing:
                    connection.execute(
                        insert(GenerationExtractionLink).values(
                            id=str(uuid4()),
                            generation_id=generation_id,
                            extraction_id=extraction_id,
                            linked_at=now,
                        )
                    )
            connection.execute(
                update(ChunkGeneration)
                .where(
                    ChunkGeneration.request_fingerprint.in_(request_fingerprints),
                    ChunkGeneration.extraction_id.is_(None),
                )
                .values(extraction_id=extraction_id)
            )

    def model_generation_is_linked(
        self,
        request_fingerprint: str,
        extraction_id: str,
    ) -> bool:
        with self.engine.connect() as connection:
            linked = connection.execute(
                select(GenerationExtractionLink.id)
                .join(
                    ChunkGeneration,
                    ChunkGeneration.id == GenerationExtractionLink.generation_id,
                )
                .where(
                    ChunkGeneration.request_fingerprint == request_fingerprint,
                    GenerationExtractionLink.extraction_id == extraction_id,
                )
            ).scalar_one_or_none()
        return linked is not None

    def get_analysis(self, analysis_id: str) -> AnalysisOutput:
        with self.engine.connect() as connection:
            row = (
                connection.execute(select(Extraction).where(Extraction.id == analysis_id))
                .mappings()
                .one()
            )
            return analysis_output_adapter.validate_json(str(row["payload_json"]))

    def latest_analysis_for_source_id(
        self, source: str, source_announcement_id: str
    ) -> AnalysisOutput:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(Extraction.payload_json)
                .join(
                    AnnouncementVersion,
                    AnnouncementVersion.id == Extraction.announcement_version_id,
                )
                .join(Announcement, Announcement.id == AnnouncementVersion.announcement_id)
                .where(
                    Announcement.source == source,
                    Announcement.source_announcement_id == source_announcement_id,
                )
                .order_by(Extraction.created_at.desc())
                .limit(1)
            ).scalar_one()
            return analysis_output_adapter.validate_json(str(row))

    def list_live_candidates(
        self,
        *,
        data_dir: Path,
        source_ids: tuple[str, ...] = (),
        categories: tuple[str, ...] = (),
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return latest CNINFO PDFs enriched with immutable manifest provenance."""

        manifest_records: dict[str, dict[str, Any]] = {}
        for path in sorted((data_dir / "manifests").glob("cninfo-*.json")):
            try:
                manifest = CoverageManifest.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValidationError):
                continue
            for selection in manifest.selections:
                record = selection.record.model_dump(mode="json")
                source_id = record.get("source_announcement_id")
                if isinstance(source_id, str):
                    record["manifest_sha256"] = manifest.manifest_sha256
                    record["manifest_path"] = str(path.relative_to(data_dir))
                    manifest_records[source_id] = record
        with self.engine.connect() as connection:
            statement = (
                select(
                    Announcement.source_announcement_id,
                    Announcement.issuer_code,
                    AnnouncementVersion.id.label("version_id"),
                    AnnouncementVersion.content_sha256,
                    AnnouncementVersion.source_url,
                    AnnouncementVersion.pdf_url,
                    AnnouncementVersion.published_at,
                    Artifact.relative_path,
                )
                .select_from(Announcement)
                .join(
                    AnnouncementVersion,
                    AnnouncementVersion.id == Announcement.latest_version_id,
                )
                .join(Artifact, Artifact.id == AnnouncementVersion.pdf_artifact_id)
                .where(Announcement.source == "cninfo")
                .order_by(Announcement.source_announcement_id)
            )
            if source_ids:
                statement = statement.where(Announcement.source_announcement_id.in_(source_ids))
            rows = connection.execute(statement).mappings().all()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            source_id = str(row["source_announcement_id"])
            manifest_record = manifest_records.get(source_id)
            if manifest_record is None:
                continue
            category = str(manifest_record.get("category", ""))
            if categories and category not in categories:
                continue
            if category not in {
                AnnouncementCategory.EARNINGS_FORECAST.value,
                AnnouncementCategory.MAJOR_CONTRACT.value,
                AnnouncementCategory.DIVIDEND_DISTRIBUTION.value,
                AnnouncementCategory.OWNERSHIP_CHANGE.value,
            }:
                continue
            candidates.append({**dict(row), **manifest_record})
            if len(candidates) >= limit:
                break
        return candidates

    def open_reviews(self) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = (
                connection.execute(
                    select(
                        Review.id.label("review_id"),
                        Review.extraction_id,
                        Review.reasons_json,
                        Review.bundle_hash,
                        Review.created_at,
                        Extraction.payload_json,
                    )
                    .join(Extraction, Extraction.id == Review.extraction_id)
                    .where(Review.status == "open")
                    .order_by(Review.created_at)
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    def resolve_review(self, review_id: str, imported_extraction_id: str) -> None:
        with self.engine.begin() as connection:
            result = connection.execute(
                update(Review)
                .where(Review.id == review_id, Review.status == "open")
                .values(
                    status="resolved",
                    imported_extraction_id=imported_extraction_id,
                    resolved_at=utc_now(),
                )
            )
            if result.rowcount != 1:
                raise ValueError("review is not open or does not exist")

    def review_matches(self, review_id: str, original_analysis_id: str, bundle_hash: str) -> bool:
        with self.engine.connect() as connection:
            value = connection.execute(
                select(Review.id).where(
                    Review.id == review_id,
                    Review.extraction_id == original_analysis_id,
                    Review.bundle_hash == bundle_hash,
                    Review.status == "open",
                )
            ).scalar_one_or_none()
            return value is not None

    def persist_document(self, version_id: str, document: ParsedDocument) -> str:
        with self.engine.begin() as connection:
            existing = (
                connection.execute(
                    select(Document).where(Document.announcement_version_id == version_id)
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return str(existing["id"])
            document_id = str(uuid4())
            connection.execute(
                insert(Document).values(
                    id=document_id,
                    announcement_version_id=version_id,
                    parser_version="parser_config_v1",
                    page_count=document.page_count,
                    quality_status=(
                        "usable"
                        if all(page.quality.usable for page in document.pages)
                        else "low_quality"
                    ),
                    coverage_json=json.dumps(
                        {
                            "coverage_pages": document.coverage_pages,
                            "omitted_ranges": document.omitted_ranges,
                            "coverage_reason": document.coverage_reason,
                        },
                        ensure_ascii=False,
                    ),
                    created_at=utc_now(),
                )
            )
            for parsed_page in document.pages:
                connection.execute(
                    insert(Page).values(
                        id=str(uuid4()),
                        document_id=document_id,
                        page_number=parsed_page.page,
                        raw_text_artifact_id=None,
                        normalized_text_hash=parsed_page.text_hash,
                        blocks_json=json.dumps(parsed_page.blocks, ensure_ascii=False),
                        words_json=json.dumps(parsed_page.words, ensure_ascii=False),
                        quality_json=parsed_page.quality.model_dump_json(),
                        is_usable=parsed_page.quality.usable,
                    )
                )
            return document_id

    def record_stage(
        self,
        *,
        run_id: str,
        version_id: str,
        stage: str,
        status: str,
        input_hash: str,
        output_hash: str | None = None,
        error_code: str | None = None,
    ) -> None:
        now = utc_now()
        values = {
            "id": str(uuid4()),
            "run_id": run_id,
            "trace_id": run_id,
            "announcement_version_id": version_id,
            "stage": stage,
            "status": status,
            "attempt": 1,
            "owner": "single-writer",
            "lease_expires_at": None,
            "next_retry_at": None,
            "input_hash": input_hash,
            "output_hash": output_hash,
            "error_code": error_code,
            "duration_ms": None,
            "stage_version": f"{stage}.v1",
            "created_at": now,
            "updated_at": now,
        }
        try:
            with self.engine.begin() as connection:
                connection.execute(insert(StageEvent).values(**values))
        except IntegrityError:
            with self.engine.begin() as connection:
                connection.execute(
                    update(StageEvent)
                    .where(
                        StageEvent.announcement_version_id == version_id,
                        StageEvent.stage == stage,
                        StageEvent.input_hash == input_hash,
                        StageEvent.stage_version == f"{stage}.v1",
                    )
                    .values(
                        run_id=run_id,
                        status=status,
                        output_hash=output_hash,
                        error_code=error_code,
                        updated_at=now,
                    )
                )

    def persist_analysis_and_score(
        self,
        *,
        run_id: str,
        version_id: str,
        analysis: AnalysisOutput,
        score: ScoreArtifact,
        source_kind: str = "model",
        parent_extraction_id: str | None = None,
    ) -> None:
        now = utc_now()
        with self.engine.begin() as connection:
            connection.execute(
                insert(Extraction).values(
                    id=analysis.analysis_id,
                    announcement_version_id=version_id,
                    run_id=run_id,
                    schema_version=analysis.schema_version,
                    category=analysis.predicted_category,
                    payload_json=analysis.model_dump_json(),
                    validation_json=analysis.validation.model_dump_json(),
                    metadata_json=analysis.extraction_metadata.model_dump_json(),
                    parent_extraction_id=parent_extraction_id,
                    source_kind=source_kind,
                    created_at=now,
                )
            )
            all_evidence = list(analysis.category_evidence)
            if analysis.payload is not None:
                payload_dump = analysis.payload.model_dump()
                for value in payload_dump.values():
                    self._collect_evidence(value, all_evidence)
            for evidence in {item.evidence_id: item for item in all_evidence}.values():
                connection.execute(
                    insert(EvidenceRecord).values(
                        id=str(uuid4()),
                        extraction_id=analysis.analysis_id,
                        evidence_id=evidence.evidence_id,
                        field_path=evidence.field_path,
                        page_number=evidence.page,
                        evidence_text=evidence.evidence_text,
                        bbox_json=json.dumps(evidence.bbox) if evidence.bbox else None,
                        method=evidence.text_extraction_method,
                        source_text_hash=evidence.source_text_hash,
                        locatable=evidence.locatable,
                    )
                )
            connection.execute(
                insert(ScoreRecord).values(
                    id=score.score_artifact_id,
                    extraction_id=analysis.analysis_id,
                    rubric_version=score.rubric_version,
                    score_status=score.score_status,
                    importance=str(score.importance) if score.importance is not None else None,
                    quality_score=str(score.final_quality_score),
                    artifact_json=score.model_dump_json(),
                    calculation_trace_hash=score.calculation_trace_hash,
                    created_at=now,
                )
            )
            if score.score_status != "eligible":
                connection.execute(
                    insert(Review).values(
                        id=str(uuid4()),
                        extraction_id=analysis.analysis_id,
                        status="open",
                        reasons_json=json.dumps(
                            analysis.validation.manual_review_reasons, ensure_ascii=False
                        ),
                        bundle_hash=score.calculation_trace_hash,
                        imported_extraction_id=None,
                        created_at=now,
                        resolved_at=None,
                    )
                )

    @classmethod
    def _collect_evidence(cls, value: Any, target: list[Any]) -> None:
        if isinstance(value, dict):
            if "evidence_id" in value and "field_path" in value:
                from app.domain.facts import Evidence

                target.append(Evidence.model_validate(value))
            else:
                for child in value.values():
                    cls._collect_evidence(child, target)
        elif isinstance(value, (list, tuple)):
            for child in value:
                cls._collect_evidence(child, target)

    def list_results(self) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = (
                connection.execute(
                    select(
                        Announcement.source,
                        Announcement.source_announcement_id,
                        AnnouncementVersion.id.label("version_id"),
                        Extraction.id.label("analysis_id"),
                        Extraction.category,
                        ScoreRecord.score_status,
                        ScoreRecord.importance,
                    )
                    .join(
                        AnnouncementVersion, AnnouncementVersion.announcement_id == Announcement.id
                    )
                    .join(Extraction, Extraction.announcement_version_id == AnnouncementVersion.id)
                    .join(ScoreRecord, ScoreRecord.extraction_id == Extraction.id)
                    .order_by(Announcement.source_announcement_id, Extraction.created_at.desc())
                )
                .mappings()
                .all()
            )
            latest: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for row in rows:
                identity = (str(row["source"]), str(row["source_announcement_id"]))
                if identity in seen:
                    continue
                seen.add(identity)
                latest.append(dict(row))
            return latest
