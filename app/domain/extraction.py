"""Top-level extraction contract as a discriminated union."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from app.domain.enums import (
    AnnouncementCategory,
    RevisionRelation,
    ScoreStatus,
)
from app.domain.facts import Evidence, Fact, SourceValue
from app.domain.payloads import (
    DividendDistributionPayload,
    EarningsForecastPayload,
    MajorContractPayload,
    MajorContractPayloadV2,
    OwnershipChangePayload,
)


class CommonAnnouncement(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    source_announcement_id: str
    source_url: str
    pdf_url: str
    issuer_name: Fact[str]
    issuer_code: Fact[str]
    title: Fact[str]
    publish_at: SourceValue[datetime]
    sign_date: Fact[date]
    announcement_number: Fact[str] | None = None
    source_query_category: str | None = None
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision_group_id: str | None = None
    revision_relation: RevisionRelation = RevisionRelation.NONE
    supersedes_version_id: str | None = None
    conflict_flags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def supersedes_relation_is_consistent(self) -> CommonAnnouncement:
        if (
            self.revision_relation == RevisionRelation.CONFIRMED_SUPERSEDES
            and self.supersedes_version_id is None
        ):
            raise ValueError("confirmed supersedes requires supersedes_version_id")
        return self


class SummaryClaim(BaseModel):
    model_config = ConfigDict(frozen=True)

    claim_id: str
    text: str = Field(min_length=1)
    supporting_field_paths: tuple[str, ...] = Field(min_length=1)
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    contains_benchmark_comparison: bool = False

    @model_validator(mode="after")
    def disallow_unsourced_benchmark_claims(self) -> SummaryClaim:
        forbidden = ("超预期", "不及预期")
        if self.contains_benchmark_comparison or any(term in self.text for term in forbidden):
            raise ValueError(
                "benchmark comparisons require an external benchmark object not in MVP"
            )
        return self


class ValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_valid: bool
    business_rules_valid: bool
    evidence_valid: bool
    score_coverage: Decimal = Field(ge=0, le=1)
    quality_score: Decimal = Field(ge=0, le=1)
    score_status: ScoreStatus
    error_codes: tuple[str, ...] = ()
    manual_review_reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def eligible_requires_all_validation_gates(self) -> ValidationResult:
        if self.score_status == ScoreStatus.ELIGIBLE:
            if not (self.schema_valid and self.business_rules_valid and self.evidence_valid):
                raise ValueError(
                    "eligible status requires schema, business, and evidence validation"
                )
            if self.score_coverage < Decimal("0.80"):
                raise ValueError("eligible status requires score coverage of at least 0.80")
            if self.quality_score < Decimal("0.70"):
                raise ValueError("eligible status requires quality score of at least 0.70")
        if not self.evidence_valid and self.quality_score != Decimal(0):
            raise ValueError("invalid critical evidence requires zero quality")
        return self


class ExtractionMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    model_id: str
    model_snapshot: str | None = None
    tested_at: datetime | None = None
    temperature: Decimal
    top_p: Decimal
    seed: int | None = None
    system_prompt_hash: str
    user_prompt_hash: str
    prompt_version: str
    schema_version: Literal["extraction.v1", "extraction.v2"] = "extraction.v1"
    input_text_hash: str
    coverage_pages: tuple[int, ...]
    total_pages: int = Field(ge=1)
    omitted_ranges: tuple[str, ...] = ()
    coverage_reason: str
    raw_model_artifact_ref: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cost: Decimal | None = Field(default=None, ge=0)
    latency_ms: int = Field(ge=0)
    call_status: str
    parser_version: str
    classifier_version: str
    run_mode: Literal["replay", "live"]
    evidence_policy_version: str = "locatability_v1"


class AnalysisBase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["extraction.v1", "extraction.v2"] = "extraction.v1"
    analysis_id: str
    announcement_version_id: str
    announcement: CommonAnnouncement
    category_evidence: tuple[Evidence, ...]
    summary_claims: tuple[SummaryClaim, ...]
    validation: ValidationResult
    extraction_metadata: ExtractionMetadata


class EarningsForecastAnalysis(AnalysisBase):
    predicted_category: Literal[AnnouncementCategory.EARNINGS_FORECAST]
    payload: EarningsForecastPayload


class MajorContractAnalysis(AnalysisBase):
    predicted_category: Literal[AnnouncementCategory.MAJOR_CONTRACT]
    payload: MajorContractPayload | MajorContractPayloadV2

    @model_validator(mode="after")
    def payload_matches_schema_version(self) -> MajorContractAnalysis:
        if self.schema_version == "extraction.v2" and not isinstance(
            self.payload, MajorContractPayloadV2
        ):
            raise ValueError("extraction.v2 requires MajorContractPayloadV2")
        if self.schema_version == "extraction.v1" and not isinstance(
            self.payload, MajorContractPayload
        ):
            raise ValueError("extraction.v1 requires MajorContractPayload")
        return self


class DividendDistributionAnalysis(AnalysisBase):
    predicted_category: Literal[AnnouncementCategory.DIVIDEND_DISTRIBUTION]
    payload: DividendDistributionPayload


class OwnershipChangeAnalysis(AnalysisBase):
    predicted_category: Literal[AnnouncementCategory.OWNERSHIP_CHANGE]
    payload: OwnershipChangePayload


class OtherAnalysis(AnalysisBase):
    schema_version: Literal["extraction.v1"] = "extraction.v1"
    predicted_category: Literal[AnnouncementCategory.OTHER]
    payload: None = None


class AmbiguousAnalysis(AnalysisBase):
    schema_version: Literal["extraction.v1"] = "extraction.v1"
    predicted_category: Literal[AnnouncementCategory.AMBIGUOUS]
    payload: None = None


AnalysisOutput: TypeAlias = Annotated[
    EarningsForecastAnalysis
    | MajorContractAnalysis
    | DividendDistributionAnalysis
    | OwnershipChangeAnalysis
    | OtherAnalysis
    | AmbiguousAnalysis,
    Field(discriminator="predicted_category"),
]

analysis_output_adapter: TypeAdapter[AnalysisOutput] = TypeAdapter(AnalysisOutput)
