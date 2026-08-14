"""One-shot, failed-fields-only repair with immutable verified fields."""

from __future__ import annotations

import copy
from typing import Any

from app.adapters.llm.base import LLMAdapter, LLMRequest


class RepairError(RuntimeError):
    pass


def _get_field_path(payload: dict[str, Any], field_path: str) -> Any:
    parts = field_path.split(".")
    if not parts or any(not part or "/" in part for part in parts):
        raise RepairError("failed fields must be safe payload field paths")
    value: Any = payload
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            raise RepairError("failed fields must be existing payload field paths")
        value = value[part]
    return value


def _set_field_path(payload: dict[str, Any], field_path: str, value: Any) -> None:
    parts = field_path.split(".")
    parent: dict[str, Any] = payload
    for part in parts[:-1]:
        nested = parent.get(part)
        if not isinstance(nested, dict):
            raise RepairError("failed fields must be existing payload field paths")
        parent = nested
    parent[parts[-1]] = value


def repair_failed_fields_once(
    *,
    original_payload: dict[str, Any],
    failed_fields: tuple[str, ...],
    error_codes: tuple[str, ...],
    allowed_evidence_ids: tuple[str, ...],
    evidence_text: str,
    adapter: LLMAdapter,
    model: str,
    target_category: str | None = None,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Apply exactly one repair response and return an auditable field diff."""

    if not failed_fields:
        raise RepairError("repair requires at least one failed field")
    for field in failed_fields:
        _get_field_path(original_payload, field)
    request = build_repair_request(
        original_payload=original_payload,
        failed_fields=failed_fields,
        error_codes=error_codes,
        allowed_evidence_ids=allowed_evidence_ids,
        evidence_text=evidence_text,
        model=model,
        target_category=target_category,
    )
    response = adapter.complete(request)
    replacements = response.payload.get("fields")
    if not isinstance(replacements, dict):
        raise RepairError("repair response must contain a fields object")
    if not replacements or set(replacements) != set(failed_fields):
        raise RepairError("repair attempted to modify verified or unknown fields")
    repaired = copy.deepcopy(original_payload)
    diff: list[dict[str, Any]] = []
    for field in failed_fields:
        before = _get_field_path(repaired, field)
        after = replacements[field]
        _set_field_path(repaired, field, after)
        diff.append(
            {
                "field": field,
                "before": before,
                "after": after,
                "error_codes": error_codes,
            }
        )
    if not diff:
        raise RepairError("repair did not return any failed field")
    return repaired, tuple(diff)


def build_repair_request(
    *,
    original_payload: dict[str, Any],
    failed_fields: tuple[str, ...],
    error_codes: tuple[str, ...],
    allowed_evidence_ids: tuple[str, ...],
    evidence_text: str,
    model: str,
    target_category: str | None = None,
) -> LLMRequest:
    """Build the canonical request separately so contract runs can audit its fingerprint."""

    return LLMRequest(
        stage="repair",
        document_text=evidence_text,
        prompt_version="repair.evidence.v6",
        schema_version="extraction.v1",
        model=model,
        generation_config={"temperature": 0, "top_p": 1, "maximum_attempts": 1},
        allowed_evidence_ids=allowed_evidence_ids,
        failed_fields=failed_fields,
        error_codes=error_codes,
        failed_candidates={
            field: _get_field_path(original_payload, field) for field in failed_fields
        },
        target_category=target_category,
    )
