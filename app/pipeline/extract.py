"""Replay candidate hydration, evidence location, and typed analysis validation."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from app.adapters.llm.base import LLMAdapter, LLMRequest
from app.adapters.llm.prompts import build_messages
from app.domain.enums import (
    AnnouncementCategory,
    ExtractionMethod,
    MissingReason,
    RevisionRelation,
    ScoreStatus,
)
from app.domain.extraction import (
    AnalysisOutput,
    CommonAnnouncement,
    ExtractionMetadata,
    SummaryClaim,
    ValidationResult,
    analysis_output_adapter,
)
from app.domain.facts import Evidence, Fact, SourceValue
from app.domain.payloads import (
    DividendDistributionPayload,
    EarningsForecastPayload,
    MajorContractPayload,
    MajorContractPayloadV2,
    OwnershipChangePayload,
)
from app.pipeline.contracts import derive_contract_scope
from app.pipeline.evidence_policy import EvidencePolicyV2
from app.pipeline.parse import ParsedDocument, locate_evidence
from app.pipeline.repair import RepairError, repair_failed_fields_once

_PAYLOAD_MODELS: dict[AnnouncementCategory, type[BaseModel]] = {
    AnnouncementCategory.EARNINGS_FORECAST: EarningsForecastPayload,
    AnnouncementCategory.MAJOR_CONTRACT: MajorContractPayload,
    AnnouncementCategory.DIVIDEND_DISTRIBUTION: DividendDistributionPayload,
    AnnouncementCategory.OWNERSHIP_CHANGE: OwnershipChangePayload,
}
EXTRACT_PROMPT_VERSION = "extract.evidence.v6"
CANDIDATE_EXTRACT_PROMPT_VERSION = "extract.evidence.v7"
MAJOR_CONTRACT_V8_PROMPT_VERSION = "extract.evidence.v8.major_contract"
EXTRACTION_SCHEMA_VERSION = "extraction.v1"
_MISSING_REASON_VALUES = {item.value for item in MissingReason}
_COMPOSITE_FIELDS: dict[str, tuple[str, ...]] = {
    "key_dates": ("record_date", "ex_date", "payment_date"),
    "price_or_range": ("lower", "upper", "currency"),
}
_DERIVED_FIELDS = {"small_base_guard_reason", "materiality_basis", "contract_scope"}


def _payload_model(
    category: AnnouncementCategory, schema_version: str
) -> type[BaseModel]:
    if category == AnnouncementCategory.MAJOR_CONTRACT and schema_version == "extraction.v2":
        return MajorContractPayloadV2
    return _PAYLOAD_MODELS[category]


class ExtractionFailure(RuntimeError):
    def __init__(self, error_codes: tuple[str, ...], message: str) -> None:
        super().__init__(message)
        self.error_codes = error_codes


def _exact_single_page_text(document: ParsedDocument, value: str) -> bool:
    return any(
        page.page in document.coverage_pages
        and page.quality.usable
        and value in page.normalized_text
        for page in document.pages
    )


def _layout_aligned_span(text: str, candidate: str) -> str | None:
    """Return the exact contiguous source span when only whitespace layout differs."""

    if candidate in text:
        return candidate
    compact_candidate = "".join(candidate.split())
    if not compact_candidate:
        return None
    compact_source: list[str] = []
    offsets: list[int] = []
    for offset, character in enumerate(text):
        if not character.isspace():
            compact_source.append(character)
            offsets.append(offset)
    start = "".join(compact_source).find(compact_candidate)
    if start < 0:
        return None
    end = start + len(compact_candidate) - 1
    return text[offsets[start] : offsets[end] + 1]


def _canonical_source_span(document: ParsedDocument, candidate: str) -> str | None:
    for page in document.pages:
        if page.page not in document.coverage_pages or not page.quality.usable:
            continue
        aligned = _layout_aligned_span(page.normalized_text, candidate)
        if aligned is not None:
            return aligned
    return None


def _fact_from_candidate(
    document: ParsedDocument,
    field_path: str,
    candidate: dict[str, Any],
) -> dict[str, Any]:
    normalized = candidate.get("value_normalized")
    raw = candidate.get("value_raw")
    if normalized is None:
        raw_missing_reason = candidate.get("missing_reason")
        missing_reason = (
            str(raw_missing_reason)
            if raw_missing_reason in _MISSING_REASON_VALUES
            else MissingReason.MODEL_MISSING.value
        )
        notes = list(candidate.get("normalization_notes") or ())
        if raw_missing_reason not in (None, *tuple(_MISSING_REASON_VALUES)):
            notes.append("unsupported model missing_reason was coerced to model_missing")
        return Fact[Any](
            value_raw=None,
            value_normalized=None,
            unit=candidate.get("unit"),
            evidence=(),
            missing_reason=MissingReason(missing_reason),
            normalization_notes=tuple(str(note) for note in notes),
        ).model_dump(mode="json")
    evidence_text = candidate.get("evidence_text")
    if not isinstance(evidence_text, str) or not evidence_text:
        raise ExtractionFailure(
            ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
            f"{field_path} has a value without evidence text",
        )
    canonical_evidence = _canonical_source_span(document, evidence_text)
    if canonical_evidence is None:
        raise ExtractionFailure(
            ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
            f"evidence for {field_path} is not an exact contiguous single-page span",
        )
    if raw is None or not isinstance(raw, str):
        raise ExtractionFailure(
            ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
            f"value_raw for {field_path} is not an exact contiguous single-page span",
        )
    canonical_raw = _layout_aligned_span(canonical_evidence, raw)
    if canonical_raw is None:
        raise ExtractionFailure(
            ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
            f"value_raw for {field_path} is not contained in its evidence",
        )
    located = locate_evidence(document, canonical_evidence)
    if located is None:
        raise ExtractionFailure(
            ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
            f"canonical evidence for {field_path} cannot be located",
        )
    page, source_hash, bbox = located
    evidence_id = hashlib.sha256(f"{field_path}|{page}|{canonical_evidence}".encode()).hexdigest()[
        :24
    ]
    evidence = Evidence(
        evidence_id=evidence_id,
        field_path=field_path,
        page=page,
        evidence_text=canonical_evidence,
        bbox=bbox,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash=source_hash,
        locatable=True,
    )
    return Fact[Any](
        value_raw=canonical_raw,
        value_normalized=normalized,
        unit=candidate.get("unit"),
        evidence=(evidence,),
        missing_reason=None,
        normalization_notes=tuple(
            (
                *candidate.get("normalization_notes", ()),
                *(
                    ("source PDF whitespace layout was reconciled deterministically",)
                    if canonical_evidence != evidence_text or canonical_raw != raw
                    else ()
                ),
            )
        ),
    ).model_dump(mode="json")


def _hydrate_payload(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    schema_version: str = "extraction.v1",
    contract_scope: Any | None = None,
) -> dict[str, Any]:
    hydrated: dict[str, Any] = {}
    for name, candidate in payload.items():
        field_path = f"/payload/{name}"
        if name in {"key_dates", "price_or_range"} and isinstance(candidate, dict):
            hydrated[name] = {
                leaf: _fact_from_candidate(document, f"{field_path}/{leaf}", leaf_candidate)
                for leaf, leaf_candidate in candidate.items()
            }
        elif name in _DERIVED_FIELDS:
            # These are code-derived fields. Model output is never authoritative here.
            hydrated[name] = None
        elif isinstance(candidate, dict):
            hydrated[name] = _fact_from_candidate(document, field_path, candidate)
        else:
            raise ExtractionFailure(("LLM_INVALID_JSON",), f"invalid candidate field {name}")
    if category not in _PAYLOAD_MODELS:
        raise ExtractionFailure(
            ("LLM_INVALID_JSON",), "candidate category is not a typed MVP category"
        )
    if category == AnnouncementCategory.MAJOR_CONTRACT and schema_version == "extraction.v2":
        scope = contract_scope or derive_contract_scope(payload)
        hydrated["contract_scope"] = scope.model_dump(mode="json")
    return hydrated


def _evidence_failures(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    schema_version: str = "extraction.v1",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    failed: list[str] = []
    errors: list[str] = []
    for name, candidate in payload.items():
        if name in _DERIVED_FIELDS:
            continue
        if name in _COMPOSITE_FIELDS and isinstance(candidate, dict):
            leaves = tuple((f"{name}.{leaf_name}", leaf) for leaf_name, leaf in candidate.items())
        else:
            leaves = ((name, candidate),)
        for field_path, leaf in leaves:
            try:
                if not isinstance(leaf, dict):
                    raise ExtractionFailure(
                        ("LLM_INVALID_JSON",), "candidate leaf is not an object"
                    )
                if leaf.get("value_normalized") is None:
                    continue
                evidence_text = leaf.get("evidence_text")
                if not isinstance(evidence_text, str) or not evidence_text:
                    raise ExtractionFailure(
                        ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
                        "present candidate has no evidence text",
                    )
                canonical_evidence = _canonical_source_span(document, evidence_text)
                if canonical_evidence is None:
                    raise ExtractionFailure(
                        ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
                        "candidate evidence is not an exact contiguous single-page span",
                    )
                raw = leaf.get("value_raw")
                if not isinstance(raw, str):
                    raise ExtractionFailure(
                        ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
                        "candidate value_raw is not an exact contiguous single-page span",
                    )
                if _layout_aligned_span(canonical_evidence, raw) is None:
                    raise ExtractionFailure(
                        ("EVIDENCE_NOT_LOCATABLE_CRITICAL",),
                        "candidate value_raw is not contained in its evidence",
                    )
                if schema_version == "extraction.v2":
                    decision = EvidencePolicyV2().evaluate(
                        category=category,
                        field_path=f"/payload/{field_path.replace('.', '/')}",
                        evidence_text=canonical_evidence,
                        value_raw=raw,
                        value_normalized=leaf.get("value_normalized"),
                        unit=leaf.get("unit"),
                    )
                    if not decision.sufficient:
                        raise ExtractionFailure(
                            decision.error_codes,
                            decision.reason or "field evidence is insufficient",
                        )
            except ExtractionFailure as exc:
                failed.append(field_path)
                errors.extend(exc.error_codes)
    return tuple(dict.fromkeys(failed)), tuple(dict.fromkeys(errors))


def _schema_failures(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    schema_version: str = "extraction.v1",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Map typed payload validation errors to the smallest repairable field path."""

    try:
        hydrated = _hydrate_payload(document, category, payload, schema_version)
        _payload_model(category, schema_version).model_validate(hydrated)
    except ValidationError as exc:
        fields: list[str] = []
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            location = error.get("loc", ())
            if location and isinstance(location[0], str) and location[0] in payload:
                top = location[0]
                if (
                    top in _COMPOSITE_FIELDS
                    and len(location) > 1
                    and isinstance(location[1], str)
                    and isinstance(payload.get(top), dict)
                    and location[1] in payload[top]
                ):
                    fields.append(f"{top}.{location[1]}")
                else:
                    fields.append(top)
            elif not location:
                fields.extend(_root_error_fields(category, str(error.get("msg", ""))))
        if not fields:
            fields.extend(field for field in payload if field not in _DERIVED_FIELDS)
        return tuple(dict.fromkeys(fields)), ("LLM_INVALID_JSON",)
    except ExtractionFailure:
        # Evidence failures are collected independently before this function is called.
        return (), ()
    return (), ()


def _candidate_failures(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    schema_version: str = "extraction.v1",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    evidence_fields, evidence_errors = _evidence_failures(
        document, category, payload, schema_version
    )
    schema_input = (
        _downgrade_failed_evidence_fields(payload, evidence_fields) if evidence_fields else payload
    )
    schema_fields, schema_errors = _schema_failures(
        document, category, schema_input, schema_version
    )
    return (
        tuple(dict.fromkeys((*evidence_fields, *schema_fields))),
        tuple(dict.fromkeys((*evidence_errors, *schema_errors))),
    )


def _stabilize_after_repair_exhaustion(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    failed_fields: tuple[str, ...],
    schema_version: str,
) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    """Downgrade latent failures without making a second model repair call.

    A field type failure can prevent category-level validators from running. Once
    that field is downgraded, a hidden cross-field conflict may become visible.
    Iterate only deterministic missing-value downgrades until the candidate is
    stable; no provider call occurs here.
    """

    exhausted = list(dict.fromkeys(failed_fields))
    error_codes: list[str] = []
    stabilized = _downgrade_failed_evidence_fields(payload, tuple(exhausted))
    maximum_rounds = max(
        1,
        len(payload) + sum(isinstance(value, dict) for value in payload.values()),
    )
    for _ in range(maximum_rounds):
        latent_fields, latent_codes = _candidate_failures(
            document, category, stabilized, schema_version
        )
        error_codes.extend(latent_codes)
        new_fields = tuple(field for field in latent_fields if field not in exhausted)
        if not new_fields:
            return (
                stabilized,
                tuple(exhausted),
                tuple(dict.fromkeys(error_codes)),
            )
        exhausted.extend(new_fields)
        stabilized = _downgrade_failed_evidence_fields(stabilized, new_fields)
    raise ExtractionFailure(
        ("LLM_INVALID_JSON",),
        "candidate did not stabilize after deterministic post-repair downgrade",
    )


def _root_error_fields(category: AnnouncementCategory, message: str) -> tuple[str, ...]:
    """Conservatively identify fields involved in category-level validators."""

    lowered = message.lower()
    if category == AnnouncementCategory.EARNINGS_FORECAST:
        if "forecast" in lowered:
            return ("forecast_lower", "forecast_upper")
        if "yoy" in lowered:
            return ("yoy_lower", "yoy_upper")
    if category == AnnouncementCategory.MAJOR_CONTRACT:
        if "requires currency" in lowered:
            return ("amount", "currency")
        if "amount" in lowered:
            return ("amount",)
        if "revenue" in lowered:
            return ("revenue_ratio",)
    if category == AnnouncementCategory.DIVIDEND_DISTRIBUTION:
        for name in ("base_shares", "cash_per_10", "bonus_per_10", "conversion_per_10"):
            if name in lowered:
                return (name,)
    if category == AnnouncementCategory.OWNERSHIP_CHANGE:
        if "price" in lowered:
            return ("price_or_range.lower", "price_or_range.upper")
        if "shares" in lowered:
            return ("shares",)
        if "before/after" in lowered or "change_ratio" in lowered:
            return ("ratio_before", "ratio_after", "change_ratio")
        for name in ("ratio_before", "ratio_after", "change_ratio"):
            if name in lowered:
                return (name,)
    return ()


def _missing_candidate(candidate: Any) -> dict[str, Any]:
    unit = candidate.get("unit") if isinstance(candidate, dict) else None
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": unit,
        "evidence_text": None,
        "missing_reason": "model_missing",
        "normalization_notes": [
            "one-shot evidence repair remained non-locatable; value was not retained"
        ],
    }


def _canonicalize_payload_shape(
    category: AnnouncementCategory, payload: dict[str, Any], schema_version: str
) -> tuple[dict[str, Any], tuple[str, ...], bool]:
    """Freeze the category shape and make missing fields eligible for one repair."""

    expected = tuple(_payload_model(category, schema_version).model_fields)
    canonical: dict[str, Any] = {}
    missing_paths: list[str] = []
    extra_present = any(name not in expected for name in payload)
    for name in expected:
        if name in _DERIVED_FIELDS:
            canonical[name] = None
            continue
        candidate = payload.get(name)
        if name in _COMPOSITE_FIELDS:
            source = candidate if isinstance(candidate, dict) else {}
            extra_present = extra_present or any(
                leaf not in _COMPOSITE_FIELDS[name] for leaf in source
            )
            nested: dict[str, Any] = {}
            for leaf in _COMPOSITE_FIELDS[name]:
                if leaf in source:
                    nested[leaf] = source[leaf]
                else:
                    nested[leaf] = _missing_candidate(None)
                    missing_paths.append(f"{name}.{leaf}")
            canonical[name] = nested
        elif name in payload:
            canonical[name] = candidate
        else:
            canonical[name] = _missing_candidate(None)
            missing_paths.append(name)
    return canonical, tuple(missing_paths), extra_present


def _downgrade_failed_evidence_fields(
    payload: dict[str, Any], failed_fields: tuple[str, ...]
) -> dict[str, Any]:
    """Keep a typed result after repair exhaustion without retaining unsupported facts."""

    import copy

    downgraded = copy.deepcopy(payload)
    for field in failed_fields:
        if "." in field:
            top, leaf = field.split(".", 1)
            candidate = downgraded[top][leaf]
            downgraded[top][leaf] = _missing_candidate(candidate)
        else:
            candidate = downgraded[field]
            if field in _COMPOSITE_FIELDS and isinstance(candidate, dict):
                downgraded[field] = {
                    leaf: _missing_candidate(leaf_candidate)
                    for leaf, leaf_candidate in candidate.items()
                }
                continue
            downgraded[field] = _missing_candidate(candidate)
    return downgraded


def _common_fact(document: ParsedDocument, path: str, raw: str, normalized: Any) -> dict[str, Any]:
    """Build a PDF common fact, including short native-text signature pages.

    The per-page usability gate is correct for model extraction, but signature pages
    often contain only a company name and date.  They are still native text and may
    safely support deterministic common metadata when the exact span is locatable.
    """

    try:
        return _fact_from_candidate(
            document,
            path,
            {
                "value_raw": raw,
                "value_normalized": normalized,
                "unit": None,
                "evidence_text": raw,
            },
        )
    except ExtractionFailure:
        for page in document.pages:
            canonical = _layout_aligned_span(page.normalized_text, raw)
            if canonical is None:
                continue
            located = locate_evidence(document, canonical, usable_only=False)
            if located is None:
                continue
            page_number, source_hash, bbox = located
            evidence = Evidence(
                evidence_id=hashlib.sha256(
                    f"{path}|{page_number}|{canonical}".encode()
                ).hexdigest()[:24],
                field_path=path,
                page=page_number,
                evidence_text=canonical,
                bbox=bbox,
                text_extraction_method=ExtractionMethod.NATIVE_TEXT,
                source_text_hash=source_hash,
                locatable=True,
            )
            return Fact[Any](
                value_raw=canonical,
                value_normalized=normalized,
                unit=None,
                evidence=(evidence,),
                missing_reason=None,
                normalization_notes=("short native-text metadata page",),
            ).model_dump(mode="json")
        raise


def _summary_claim(
    *,
    category: AnnouncementCategory,
    category_evidence: Evidence,
    payload: dict[str, Any],
) -> SummaryClaim:
    labels = {
        AnnouncementCategory.EARNINGS_FORECAST: "业绩预告",
        AnnouncementCategory.MAJOR_CONTRACT: "重大合同",
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: "分红送转",
        AnnouncementCategory.OWNERSHIP_CHANGE: "股权变动",
    }
    preferred_fields = {
        AnnouncementCategory.EARNINGS_FORECAST: ("period", "change_state"),
        AnnouncementCategory.MAJOR_CONTRACT: ("subject", "binding_status"),
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: ("record_year", "stage"),
        AnnouncementCategory.OWNERSHIP_CHANGE: ("holder", "completion_status"),
    }[category]
    field_paths: list[str] = []
    evidence_ids = [category_evidence.evidence_id]
    displayed: list[str] = []
    for field in preferred_fields:
        value = payload.get(field)
        if not isinstance(value, dict) or value.get("value_normalized") is None:
            continue
        raw = value.get("value_raw")
        if raw is not None:
            displayed.append(str(raw))
        field_paths.append(f"/payload/{field}")
        evidence_ids.extend(
            str(item["evidence_id"]) for item in value.get("evidence", []) if item.get("locatable")
        )
    detail = "、".join(displayed)
    text = f"公告披露{labels[category]}事项"
    if detail:
        text += f"\uff0c关键原文值包括{detail}"
    text += "。"
    return SummaryClaim(
        claim_id=hashlib.sha256(f"summary|{category.value}|{detail}".encode()).hexdigest()[:24],
        text=text,
        supporting_field_paths=tuple(field_paths or ("/predicted_category",)),
        evidence_ids=tuple(dict.fromkeys(evidence_ids)),
        contains_benchmark_comparison=False,
    )


def extract_with_adapter(
    *,
    document: ParsedDocument,
    title: str,
    category: AnnouncementCategory,
    source_metadata: dict[str, Any],
    adapter: LLMAdapter,
    model: str = "replay-fixture-v1",
    schema_version: str = EXTRACTION_SCHEMA_VERSION,
    prompt_version: str | None = None,
) -> tuple[AnalysisOutput, str]:
    if schema_version == "extraction.v2" and category != AnnouncementCategory.MAJOR_CONTRACT:
        payload_schema_version = "extraction.v1"
    else:
        payload_schema_version = schema_version
    if schema_version not in {"extraction.v1", "extraction.v2"}:
        raise ValueError("unsupported extraction schema version")
    request = build_extraction_request(
        document,
        category,
        model=model,
        schema_version=payload_schema_version,
        prompt_version=prompt_version,
    )
    response = adapter.complete(request)
    messages = build_messages(request)
    candidate = response.payload
    candidate_category = AnnouncementCategory(candidate.get("predicted_category", category.value))
    if candidate_category != category:
        raise ExtractionFailure(("CATEGORY_CONFLICT",), "rule and model category disagree")
    payload_candidate = candidate.get("payload")
    if not isinstance(payload_candidate, dict):
        raise ExtractionFailure(("LLM_INVALID_JSON",), "payload must be an object")
    payload_candidate, shape_missing_fields, shape_extra_present = _canonicalize_payload_shape(
        category, payload_candidate, payload_schema_version
    )
    scope_review = False
    contract_scope = None
    if (
        category == AnnouncementCategory.MAJOR_CONTRACT
        and payload_schema_version == "extraction.v2"
    ):
        initial_contract_scope = derive_contract_scope(payload_candidate)
        if initial_contract_scope.value.value == "multi_contract_unresolved":
            payload_candidate = _downgrade_failed_evidence_fields(
                payload_candidate, ("counterparty", "subject", "amount")
            )
            scope_review = True
    repair_exhausted_fields: tuple[str, ...] = ()
    repair_exhausted_error_codes: tuple[str, ...] = ()
    failed_fields, error_codes = _candidate_failures(
        document, category, payload_candidate, payload_schema_version
    )
    initial_insufficient_fields = tuple(
        field for field in failed_fields if "EVIDENCE_INSUFFICIENT_FIELD" in error_codes
    )
    failed_fields = tuple(dict.fromkeys((*shape_missing_fields, *failed_fields)))
    if shape_missing_fields or shape_extra_present:
        error_codes = tuple(dict.fromkeys((*error_codes, "LLM_INVALID_JSON")))
    if failed_fields:
        try:
            payload_candidate, _repair_diff = repair_failed_fields_once(
                original_payload=payload_candidate,
                failed_fields=failed_fields,
                error_codes=error_codes,
                allowed_evidence_ids=tuple(
                    page.text_hash
                    for page in document.pages
                    if page.page in document.coverage_pages and page.quality.usable
                ),
                evidence_text=document.full_text,
                adapter=adapter,
                model=model,
                target_category=category.value,
            )
        except RepairError:
            repair_exhausted_fields = failed_fields
            repair_exhausted_error_codes = error_codes
        else:
            repair_exhausted_fields, repair_exhausted_error_codes = _candidate_failures(
                document, category, payload_candidate, payload_schema_version
            )
        if repair_exhausted_fields:
            (
                payload_candidate,
                repair_exhausted_fields,
                latent_error_codes,
            ) = _stabilize_after_repair_exhaustion(
                document,
                category,
                payload_candidate,
                repair_exhausted_fields,
                payload_schema_version,
            )
            repair_exhausted_error_codes = tuple(
                dict.fromkeys((*repair_exhausted_error_codes, *latent_error_codes))
            )
    if (
        category == AnnouncementCategory.MAJOR_CONTRACT
        and payload_schema_version == "extraction.v2"
    ):
        # The derived trace must reference the final accepted/downgraded facts, not a
        # pre-repair candidate that may no longer exist in the typed payload.
        contract_scope = derive_contract_scope(payload_candidate)
    hydrated_payload = _hydrate_payload(
        document,
        category,
        payload_candidate,
        payload_schema_version,
        contract_scope=contract_scope,
    )
    issuer_name = str(source_metadata["issuer_name"])
    issuer_code = str(source_metadata["issuer_code"])
    sign_date_candidate = source_metadata.get("sign_date")
    publication = datetime.fromisoformat(str(source_metadata["publish_at"])).astimezone(UTC)
    raw_response_hash = str(source_metadata["raw_response_sha256"])
    common = CommonAnnouncement.model_validate(
        {
            "source": source_metadata.get("source", "offline_fixture"),
            "source_announcement_id": source_metadata["source_announcement_id"],
            "source_url": source_metadata["source_url"],
            "pdf_url": source_metadata["pdf_url"],
            "issuer_name": _common_fact(
                document, "/announcement/issuer_name", issuer_name, issuer_name
            ),
            "issuer_code": _common_fact(
                document, "/announcement/issuer_code", issuer_code, issuer_code
            ),
            "title": _common_fact(document, "/announcement/title", title, title),
            "publish_at": SourceValue[datetime](
                value_raw=str(source_metadata["publish_at"]),
                value_normalized=publication,
                source_record_path=str(
                    source_metadata.get(
                        "publish_at_source_record_path",
                        "/announcements/0/announcementTime",
                    )
                ),
                raw_response_sha256=raw_response_hash,
            ).model_dump(mode="json"),
            "sign_date": (
                _common_fact(
                    document,
                    "/announcement/sign_date",
                    str(source_metadata.get("sign_date_raw", sign_date_candidate)),
                    str(sign_date_candidate),
                )
                if sign_date_candidate is not None
                else Fact[date](
                    value_raw=None,
                    value_normalized=None,
                    unit=None,
                    evidence=(),
                    missing_reason=MissingReason.PARSER_MISSING,
                    normalization_notes=("no exact PDF sign date was parsed",),
                ).model_dump(mode="json")
            ),
            "announcement_number": None,
            "source_query_category": source_metadata.get("source_query_category"),
            "content_sha256": document.content_sha256,
            "revision_group_id": None,
            "revision_relation": RevisionRelation.NONE,
            "supersedes_version_id": None,
            "conflict_flags": (),
        }
    )
    title_location = locate_evidence(document, title)
    if title_location is None:
        raise ExtractionFailure(("EVIDENCE_NOT_LOCATABLE_CRITICAL",), "title not locatable")
    page, source_hash, bbox = title_location
    category_evidence = Evidence(
        evidence_id=hashlib.sha256(f"category|{title}".encode()).hexdigest()[:24],
        field_path="/predicted_category",
        page=page,
        evidence_text=title,
        bbox=bbox,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash=source_hash,
        locatable=True,
    )
    summary_claim = _summary_claim(
        category=category,
        category_evidence=category_evidence,
        payload=hydrated_payload,
    )
    repair_errors = (
        ("REPAIR_EXHAUSTED", *repair_exhausted_error_codes)
        if repair_exhausted_fields or shape_extra_present
        else ()
    )
    repair_reasons = (
        (("one-shot evidence repair exhausted for fields: " + ", ".join(repair_exhausted_fields)),)
        if repair_exhausted_fields
        else ()
    )
    if shape_extra_present:
        repair_reasons = (*repair_reasons, "model payload contained unsupported extra fields")
    if scope_review:
        repair_errors = (*repair_errors, "MULTI_CONTRACT_SCALAR_UNRESOLVED")
        repair_reasons = (
            *repair_reasons,
            "multiple contracts lacked one source-supported scalar representation",
        )
    insufficient_after_repair = bool(repair_exhausted_fields and initial_insufficient_fields)
    requires_manual_review = bool(repair_exhausted_fields or scope_review)
    validation = ValidationResult(
        schema_valid=True,
        business_rules_valid=False,
        evidence_valid=not insufficient_after_repair,
        score_coverage=Decimal(0),
        quality_score=Decimal(0),
        score_status=(
            ScoreStatus.MANUAL_REVIEW
            if requires_manual_review
            else ScoreStatus.INSUFFICIENT_DATA
        ),
        error_codes=(
            *tuple(str(code) for code in document.error_codes),
            *repair_errors,
            *(("EVIDENCE_INSUFFICIENT_FIELD",) if insufficient_after_repair else ()),
            "BUSINESS_VALIDATION_PENDING",
        ),
        manual_review_reasons=(
            *document.manual_review_reasons,
            *repair_reasons,
            "typed payload must pass category business validation before scoring",
        ),
    )
    metadata = ExtractionMetadata(
        provider=response.provider,
        model_id=response.exact_model_id,
        tested_at=(
            datetime.fromisoformat(str(source_metadata["model_tested_at"]))
            if source_metadata.get("model_tested_at")
            else None
        ),
        temperature=Decimal(0),
        top_p=Decimal(1),
        system_prompt_hash=hashlib.sha256(messages[0]["content"].encode()).hexdigest(),
        user_prompt_hash=hashlib.sha256(messages[1]["content"].encode()).hexdigest(),
        prompt_version=request.prompt_version,
        schema_version=payload_schema_version,
        input_text_hash=hashlib.sha256(document.full_text.encode()).hexdigest(),
        coverage_pages=document.coverage_pages,
        total_pages=document.page_count,
        omitted_ranges=document.omitted_ranges,
        coverage_reason=document.coverage_reason,
        raw_model_artifact_ref=response.raw_artifact_ref,
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
        latency_ms=response.latency_ms,
        call_status="succeeded",
        parser_version="parser_config_v1",
        classifier_version="title_body_rules_v1",
        run_mode=response.mode,
        evidence_policy_version=(
            EvidencePolicyV2.version
            if payload_schema_version == "extraction.v2"
            else "locatability_v1"
        ),
    )
    raw_analysis = {
        "schema_version": payload_schema_version,
        "analysis_id": str(uuid4()),
        "announcement_version_id": str(source_metadata["announcement_version_id"]),
        "announcement": common.model_dump(mode="json"),
        "predicted_category": category.value,
        "category_evidence": [category_evidence.model_dump(mode="json")],
        "payload": hydrated_payload,
        "summary_claims": [summary_claim.model_dump(mode="json")],
        "validation": validation.model_dump(mode="json"),
        "extraction_metadata": metadata.model_dump(mode="json"),
    }
    analysis = analysis_output_adapter.validate_python(raw_analysis)
    # Successful construction of the category payload above executes all Pydantic
    # range/unit/cross-field validators. Evidence hydration already required a
    # locatable, covered, usable page for every present fact.
    validated_raw = analysis.model_dump(mode="json")
    validated_raw["validation"] = analysis.validation.model_copy(
        update={
            "business_rules_valid": True,
            "error_codes": tuple(
                code
                for code in analysis.validation.error_codes
                if code != "BUSINESS_VALIDATION_PENDING"
            ),
            "manual_review_reasons": tuple(
                reason
                for reason in analysis.validation.manual_review_reasons
                if reason != "typed payload must pass category business validation before scoring"
            ),
        }
    ).model_dump(mode="json")
    return analysis_output_adapter.validate_python(validated_raw), request.fingerprint()


def build_extraction_request(
    document: ParsedDocument,
    category: AnnouncementCategory,
    *,
    model: str,
    schema_version: str = EXTRACTION_SCHEMA_VERSION,
    prompt_version: str | None = None,
) -> LLMRequest:
    resolved_prompt_version = prompt_version or (
        CANDIDATE_EXTRACT_PROMPT_VERSION
        if schema_version == "extraction.v2"
        else EXTRACT_PROMPT_VERSION
    )
    return LLMRequest(
        stage="extract",
        document_text=document.full_text,
        prompt_version=resolved_prompt_version,
        schema_version=schema_version,
        model=model,
        generation_config={"temperature": 0, "top_p": 1},
        target_category=category.value,
    )


def extract_with_replay(
    **kwargs: Any,
) -> tuple[AnalysisOutput, str]:
    """Backward-compatible alias for the now adapter-neutral extraction path."""

    return extract_with_adapter(**kwargs)


def hydrate_candidate_payload(
    document: ParsedDocument,
    category: AnnouncementCategory,
    payload: dict[str, Any],
    schema_version: str = "extraction.v1",
) -> dict[str, Any]:
    """Public boundary used by the one-shot repair workflow."""

    return _hydrate_payload(document, category, payload, schema_version)
