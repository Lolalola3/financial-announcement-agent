"""Evidence-bearing fact primitives."""

from __future__ import annotations

from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import ExtractionMethod, MissingReason

T = TypeVar("T")


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: str = Field(min_length=1)
    field_path: str = Field(pattern=r"^/")
    page: int = Field(ge=1)
    evidence_text: str = Field(min_length=1, max_length=2000)
    bbox: tuple[float, float, float, float] | None = None
    text_extraction_method: ExtractionMethod
    source_text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    locatable: bool
    sufficient: bool = True

    @model_validator(mode="after")
    def valid_bbox(self) -> Evidence:
        if self.bbox is not None:
            x0, y0, x1, y1 = self.bbox
            if x1 < x0 or y1 < y0:
                raise ValueError("bbox upper coordinates must not precede lower coordinates")
        return self


class Fact(BaseModel, Generic[T]):
    """A PDF body fact. Missing and zero remain distinct."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value_raw: str | None
    value_normalized: T | None
    unit: str | None
    evidence: tuple[Evidence, ...] = ()
    missing_reason: MissingReason | None
    normalization_notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def evidence_and_missingness_are_consistent(self) -> Fact[T]:
        if self.value_normalized is None:
            if self.missing_reason is None:
                raise ValueError("a missing value requires missing_reason")
            if self.value_raw is not None:
                raise ValueError("value_raw must be null when normalized value is missing")
        else:
            if self.value_raw is None:
                raise ValueError("a present normalized value requires value_raw")
            if self.missing_reason is not None:
                raise ValueError("a present value cannot have missing_reason")
            if not self.evidence:
                raise ValueError("a present PDF fact requires evidence")
        return self


class SourceValue(BaseModel, Generic[T]):
    """A provenance value located in an append-only raw response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value_raw: str
    value_normalized: T
    source_record_path: str = Field(pattern=r"^/")
    raw_response_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DerivedValue(BaseModel, Generic[T]):
    """A code-derived value with an executable provenance trace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: T
    rule_id: str = Field(min_length=1)
    input_field_paths: tuple[str, ...]
    supporting_evidence_ids: tuple[str, ...]
    derivation_notes: tuple[str, ...] = ()


def missing_fact(reason: MissingReason, *, unit: str | None = None) -> Fact[object]:
    return Fact(
        value_raw=None,
        value_normalized=None,
        unit=unit,
        evidence=(),
        missing_reason=reason,
        normalization_notes=(),
    )
