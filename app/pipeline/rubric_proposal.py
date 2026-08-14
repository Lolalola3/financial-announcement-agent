"""Build, validate, and apply evidence-bound rubric proposals.

The provider proposes only discrete semantic anchors.  This module delegates all
final arithmetic, coverage, quality, caps, and impact-strength calculation to the
deterministic scorer.
"""

from __future__ import annotations

import json

from pydantic import BaseModel

from app.adapters.llm.base import LLMAdapter, LLMRequest
from app.domain.extraction import AnalysisOutput
from app.domain.facts import Fact
from app.domain.rubric_proposal import (
    RubricProposalValidation,
    validate_rubric_proposal,
)
from app.rubric import RubricConfig

RUBRIC_PROPOSAL_PROMPT_VERSION = "rubric.proposal.v1"


def _verified_fact_snapshot(value: object, path: str = "/payload") -> dict[str, object]:
    snapshot: dict[str, object] = {}
    if isinstance(value, Fact):
        if value.value_normalized is None:
            return snapshot
        evidence = [
            {
                "evidence_id": item.evidence_id,
                "field_path": item.field_path,
                "evidence_text": item.evidence_text,
            }
            for item in value.evidence
            if item.locatable and item.sufficient
        ]
        if evidence:
            snapshot[path] = {
                "value_normalized": value.model_dump(mode="json")["value_normalized"],
                "unit": value.unit,
                "evidence": evidence,
            }
        return snapshot
    if isinstance(value, BaseModel):
        for name in type(value).model_fields:
            child = getattr(value, name)
            snapshot.update(_verified_fact_snapshot(child, f"{path}/{name}"))
    return snapshot


def build_rubric_proposal_request(
    analysis: AnalysisOutput,
    rubric: RubricConfig,
    *,
    model: str,
) -> LLMRequest:
    category = str(analysis.predicted_category)
    if analysis.payload is None or category not in rubric.categories:
        raise ValueError("analysis category is not rubric-scoreable")
    category_config = rubric.categories[category]
    verified_facts = _verified_fact_snapshot(analysis.payload)
    allowed_evidence_ids: set[str] = set()
    for fact in verified_facts.values():
        if not isinstance(fact, dict):
            continue
        evidence_items = fact.get("evidence")
        if not isinstance(evidence_items, list):
            continue
        for evidence in evidence_items:
            if isinstance(evidence, dict) and isinstance(evidence.get("evidence_id"), str):
                allowed_evidence_ids.add(evidence["evidence_id"])
    proposal_context = {
        "analysis_id": analysis.analysis_id,
        "rubric_version": rubric.version,
        "category": category,
        "anchors": {
            name: component.anchors
            for name, component in category_config.components.items()
        },
        "verified_facts": verified_facts,
        "category_evidence": [
            item.model_dump(mode="json")
            for item in analysis.category_evidence
            if item.locatable and item.sufficient
        ],
    }
    return LLMRequest(
        stage="semantic_score",
        document_text=json.dumps(
            proposal_context,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
        prompt_version=RUBRIC_PROPOSAL_PROMPT_VERSION,
        schema_version=analysis.schema_version,
        model=model,
        generation_config={"temperature": 0, "top_p": 1},
        allowed_evidence_ids=tuple(sorted(allowed_evidence_ids)),
        target_category=category,
    )


def propose_rubric(
    analysis: AnalysisOutput,
    rubric: RubricConfig,
    *,
    adapter: LLMAdapter,
    model: str,
) -> tuple[RubricProposalValidation, LLMRequest]:
    request = build_rubric_proposal_request(analysis, rubric, model=model)
    response = adapter.complete(request)
    validation = validate_rubric_proposal(response.payload, analysis, rubric)
    return validation, request
