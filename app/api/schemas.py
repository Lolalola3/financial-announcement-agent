"""Typed, secret-safe read-only response models for the localhost demo API.

The API never returns raw prompt text, cookies, credentials, filesystem paths,
or a whole announcement's full text in one response.  Announcement text is only
exposed page-by-page for evidence highlighting and as short retrieval snippets.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    core_ok: bool
    mode: Literal["localhost_single_writer"] = "localhost_single_writer"
    api_version: Literal["v1"] = "v1"


class AnnouncementSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    source_announcement_id: str
    version_id: str
    analysis_id: str
    category: str
    score_status: str
    importance: str | None = None
    title: str | None = None
    issuer_code: str | None = None
    published_at: datetime | None = None
    quality_score: str | None = None
    direction: str | None = None
    impact_strength: int | None = None
    open_review: bool = False


class AnnouncementPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    total: int
    items: tuple[AnnouncementSummary, ...]


class EvidenceView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: str
    field_path: str
    page_number: int
    evidence_text: str
    bbox: tuple[float, float, float, float] | None = None
    method: str
    locatable: bool


class StageEventView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: str
    status: str
    error_code: str | None = None
    duration_ms: int | None = None
    created_at: datetime


class SummaryClaimView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str
    text: str
    supporting_field_paths: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    contains_benchmark_comparison: bool = False


class AnnouncementDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    analysis_id: str
    version_id: str
    source: str
    source_announcement_id: str
    issuer_code: str | None = None
    title: str | None = None
    category: str
    published_at: datetime | None = None
    schema_version: str
    source_kind: str
    run_id: str
    payload: dict[str, Any] | None = None
    summary_claims: tuple[SummaryClaimView, ...] = ()
    evidence: tuple[EvidenceView, ...] = ()
    validation: dict[str, Any]
    score: dict[str, Any]
    rubric_version: str
    calculation_trace_hash: str
    review_status: str | None = None
    review_reasons: tuple[str, ...] = ()
    stage_events: tuple[StageEventView, ...] = ()
    page_count: int | None = None
    document_quality_status: str | None = None
    model: dict[str, Any] = Field(default_factory=dict)


class PageBlockView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    evidence_ids: tuple[str, ...] = ()


class PageTextView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version_id: str
    page_number: int
    page_count: int
    usable: bool
    quality: dict[str, Any] = Field(default_factory=dict)
    blocks: tuple[PageBlockView, ...]
    evidence: tuple[EvidenceView, ...] = ()


class RunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    mode: str
    status: str
    started_at: datetime
    completed_at: datetime | None = None
    stage_event_count: int = 0
    failed_stage_count: int = 0


class RunStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    mode: str
    status: str
    started_at: datetime
    completed_at: datetime | None = None
    stage_events: tuple[StageEventView, ...] = ()
    failure_reasons: tuple[str, ...] = ()


class ModelUsageView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    calls: int
    succeeded: int
    failed: int
    input_tokens: int
    output_tokens: int
    avg_latency_ms: float | None = None


class ModelCallStats(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_call_total: int
    provider_call_succeeded: int
    provider_call_failed: int
    provider_input_tokens: int
    provider_output_tokens: int
    provider_avg_latency_ms: float | None = None
    generation_total: int
    generation_live: int
    generation_replay: int
    generation_input_tokens: int
    generation_output_tokens: int
    by_model: tuple[ModelUsageView, ...] = ()
    by_stage: tuple[ModelUsageView, ...] = ()


class ReviewSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    review_id: str
    extraction_id: str
    source: str
    source_announcement_id: str
    category: str
    title: str | None = None
    reasons: tuple[str, ...]
    created_at: datetime


class SearchHitResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    source_id: str
    version_id: str
    page_number: int
    snippet: str
    citation: str
    rank: float
    issuer_code: str | None = None
    category: str | None = None
    published_at: str | None = None
    revision_relation: str = "none"
    hybrid_score: float | None = None
    bm25_rank: int | None = None
    vector_rank: int | None = None
    lexical_score: float | None = None
    dense_score: float | None = None


class SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["fts", "hybrid"]
    query: str
    hits: tuple[SearchHitResponse, ...]
    index_available: bool
    refused: bool = False
    refusal_code: str | None = None


class QARequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question: str = Field(min_length=1, max_length=500)
    filters: dict[str, str] = Field(default_factory=dict)
    limit: int = Field(default=5, ge=1, le=20)
    max_facts: int = Field(default=6, ge=1, le=12)
    hybrid: bool = True


class FactAnswerView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str
    snippet: str
    citations: tuple[str, ...]
    supported: bool
    refusal_code: str | None = None


class QAResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["fts", "hybrid"]
    question: str
    answer: str
    facts: tuple[FactAnswerView, ...]
    refused: bool
    refusal_code: str | None = None
    index_available: bool = True
