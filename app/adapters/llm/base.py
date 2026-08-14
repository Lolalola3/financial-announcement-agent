"""Provider-neutral, tool-free LLM boundary."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LLMRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: Literal["classify", "extract", "repair", "semantic_score"]
    document_text: str
    prompt_version: str
    schema_version: str
    model: str
    generation_config: dict[str, str | int | float | bool | dict[str, str] | None]
    allowed_evidence_ids: tuple[str, ...] = ()
    failed_fields: tuple[str, ...] = ()
    error_codes: tuple[str, ...] = ()
    target_category: str | None = None
    failed_candidates: dict[str, Any] = Field(default_factory=dict)

    def fingerprint(self) -> str:
        canonical = self.model_dump(mode="json")
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


class LLMResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload: dict[str, Any]
    provider: str
    exact_model_id: str
    mode: Literal["replay", "live"]
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    raw_artifact_ref: str | None = None

    @model_validator(mode="after")
    def forbid_deterministic_final_score_fields(self) -> LLMResponse:
        forbidden_fields = {
            "importance",
            "quality_score",
            "score_coverage",
            "impact_strength",
            "coverage",
            "cap",
            "caps",
            "cap_triggers",
            "final_score",
            "final_quality_score",
        }

        def contains_forbidden(value: Any) -> bool:
            if isinstance(value, dict):
                return bool(forbidden_fields.intersection(value)) or any(
                    contains_forbidden(child) for child in value.values()
                )
            if isinstance(value, (list, tuple)):
                return any(contains_forbidden(child) for child in value)
            return False

        if contains_forbidden(self.payload):
            raise ValueError("LLM payload cannot supply deterministic final score fields")
        return self


class LLMAdapter(ABC):
    """No network/filesystem/database/tool capability is exposed to model input."""

    @abstractmethod
    def complete(self, request: LLMRequest) -> LLMResponse:
        raise NotImplementedError
