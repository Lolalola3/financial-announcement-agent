"""Normalized SQLite persistence models."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Announcement(Base):
    __tablename__ = "announcement"
    __table_args__ = (UniqueConstraint("source", "source_announcement_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_announcement_id: Mapped[str] = mapped_column(String(128), nullable=False)
    issuer_code: Mapped[str | None] = mapped_column(String(16))
    latest_version_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    versions: Mapped[list[AnnouncementVersion]] = relationship(
        back_populates="announcement", foreign_keys="AnnouncementVersion.announcement_id"
    )


class Artifact(Base):
    __tablename__ = "artifact"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AnnouncementVersion(Base):
    __tablename__ = "announcement_version"
    __table_args__ = (
        UniqueConstraint("announcement_id", "content_sha256"),
        Index("ix_announcement_version_content_sha256", "content_sha256"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    announcement_id: Mapped[str] = mapped_column(ForeignKey("announcement.id"), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    pdf_artifact_id: Mapped[str] = mapped_column(ForeignKey("artifact.id"), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_url: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision_group_id: Mapped[str | None] = mapped_column(String(64))
    revision_relation: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    supersedes_version_id: Mapped[str | None] = mapped_column(ForeignKey("announcement_version.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    announcement: Mapped[Announcement] = relationship(
        back_populates="versions", foreign_keys=[announcement_id]
    )


class SourceFetch(Base):
    __tablename__ = "source_fetch"
    __table_args__ = (Index("ix_source_fetch_run_source", "run_id", "actual_source"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    requested_source: Mapped[str] = mapped_column(String(32), nullable=False)
    actual_source: Mapped[str] = mapped_column(String(32), nullable=False)
    fallback_reason: Mapped[str | None] = mapped_column(String(128))
    circuit_state: Mapped[str] = mapped_column(String(16), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    response_artifact_id: Mapped[str | None] = mapped_column(ForeignKey("artifact.id"))
    http_status: Mapped[int | None] = mapped_column(Integer)
    response_headers_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Document(Base):
    __tablename__ = "document"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    announcement_version_id: Mapped[str] = mapped_column(
        ForeignKey("announcement_version.id"), unique=True, nullable=False
    )
    parser_version: Mapped[str] = mapped_column(String(64), nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    quality_status: Mapped[str] = mapped_column(String(32), nullable=False)
    coverage_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Page(Base):
    __tablename__ = "page"
    __table_args__ = (UniqueConstraint("document_id", "page_number"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("document.id"), nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_text_artifact_id: Mapped[str | None] = mapped_column(ForeignKey("artifact.id"))
    normalized_text_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    blocks_json: Mapped[str] = mapped_column(Text, nullable=False)
    words_json: Mapped[str] = mapped_column(Text, nullable=False)
    quality_json: Mapped[str] = mapped_column(Text, nullable=False)
    is_usable: Mapped[bool] = mapped_column(Boolean, nullable=False)


class AnalysisRun(Base):
    __tablename__ = "analysis_run"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StageEvent(Base):
    __tablename__ = "stage_event"
    __table_args__ = (
        UniqueConstraint(
            "announcement_version_id", "stage", "input_hash", "stage_version", name="uq_stage_input"
        ),
        Index("ix_stage_claim", "status", "lease_expires_at", "next_retry_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("analysis_run.id"), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    announcement_version_id: Mapped[str] = mapped_column(
        ForeignKey("announcement_version.id"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output_hash: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    stage_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Extraction(Base):
    __tablename__ = "extraction"
    __table_args__ = (
        Index("ix_extraction_version_created", "announcement_version_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    announcement_version_id: Mapped[str] = mapped_column(
        ForeignKey("announcement_version.id"), nullable=False
    )
    run_id: Mapped[str] = mapped_column(ForeignKey("analysis_run.id"), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    validation_json: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False)
    parent_extraction_id: Mapped[str | None] = mapped_column(ForeignKey("extraction.id"))
    source_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EvidenceRecord(Base):
    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("extraction_id", "evidence_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    extraction_id: Mapped[str] = mapped_column(ForeignKey("extraction.id"), nullable=False)
    evidence_id: Mapped[str] = mapped_column(String(128), nullable=False)
    field_path: Mapped[str] = mapped_column(Text, nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence_text: Mapped[str] = mapped_column(Text, nullable=False)
    bbox_json: Mapped[str | None] = mapped_column(Text)
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    source_text_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    locatable: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ScoreRecord(Base):
    __tablename__ = "score"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    extraction_id: Mapped[str] = mapped_column(
        ForeignKey("extraction.id"), unique=True, nullable=False
    )
    rubric_version: Mapped[str] = mapped_column(String(32), nullable=False)
    score_status: Mapped[str] = mapped_column(String(32), nullable=False)
    importance: Mapped[str | None] = mapped_column(String(32))
    quality_score: Mapped[str] = mapped_column(String(32), nullable=False)
    artifact_json: Mapped[str] = mapped_column(Text, nullable=False)
    calculation_trace_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class VersionedAsset(Base):
    __tablename__ = "versioned_asset"
    __table_args__ = (UniqueConstraint("kind", "version"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Review(Base):
    __tablename__ = "review"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    extraction_id: Mapped[str] = mapped_column(ForeignKey("extraction.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    reasons_json: Mapped[str] = mapped_column(Text, nullable=False)
    bundle_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_extraction_id: Mapped[str | None] = mapped_column(ForeignKey("extraction.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChunkGeneration(Base):
    __tablename__ = "chunk_generation"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    extraction_id: Mapped[str | None] = mapped_column(ForeignKey("extraction.id"))
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)
    generation_config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_artifact_id: Mapped[str | None] = mapped_column(ForeignKey("artifact.id"))
    usage_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class GenerationExtractionLink(Base):
    """Many-to-many audit link for generations reused by later analyses."""

    __tablename__ = "generation_extraction_link"
    __table_args__ = (UniqueConstraint("generation_id", "extraction_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation_id: Mapped[str] = mapped_column(ForeignKey("chunk_generation.id"), nullable=False)
    extraction_id: Mapped[str] = mapped_column(ForeignKey("extraction.id"), nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProviderCall(Base):
    """Append-only audit event for intentional no-cache experiment calls."""

    __tablename__ = "provider_call"
    __table_args__ = (
        Index("ix_provider_call_logical_input", "logical_input_hash", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    experiment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_id: Mapped[str | None] = mapped_column(String(36))
    logical_input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    response_artifact_id: Mapped[str | None] = mapped_column(ForeignKey("artifact.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RubricProposalRecord(Base):
    """Append-only validation result; it never replaces the deterministic score row."""

    __tablename__ = "rubric_proposal"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    extraction_id: Mapped[str] = mapped_column(ForeignKey("extraction.id"), nullable=False)
    provider_call_id: Mapped[str] = mapped_column(ForeignKey("provider_call.id"), nullable=False)
    proposal_version: Mapped[str] = mapped_column(String(32), nullable=False)
    rubric_version: Mapped[str] = mapped_column(String(32), nullable=False)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    validation_json: Mapped[str] = mapped_column(Text, nullable=False)
    validation_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
