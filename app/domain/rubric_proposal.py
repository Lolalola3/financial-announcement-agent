"""Constrained, evidence-bound semantic proposals for deterministic rubric scoring.

The model may propose discrete rubric anchors and a direction.  This module never
calculates, accepts, or represents an official final score.  Formal score execution
remains the responsibility of deterministic code.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.domain.enums import Direction
from app.domain.extraction import AnalysisOutput
from app.domain.facts import DerivedValue, Evidence, Fact, SourceValue
from app.domain.scoring import ComponentName
from app.rubric import PAYLOAD_FIELDS, RubricConfig

ProposalVersion = Literal["rubric_proposal.v1"]
FormallyAdoptableComponentName = Literal["scope", "governance_relevance"]
AuditOnlyComponentName = Literal["materiality", "certainty"]
RejectionCode = Literal[
    "FORBIDDEN_KEY",
    "SCHEMA_INVALID",
    "ANALYSIS_ID_MISMATCH",
    "RUBRIC_VERSION_MISMATCH",
    "ANALYSIS_NOT_VALIDATED",
    "CATEGORY_NOT_SCOREABLE",
    "COMPONENT_SET_INVALID",
    "DUPLICATE_REFERENCE",
    "INVALID_ANCHOR",
    "FIELD_PATH_NOT_ALLOWED",
    "FIELD_NOT_VALIDATED",
    "EVIDENCE_ID_NOT_VALIDATED",
    "EVIDENCE_PATH_MISMATCH",
]

_COMPONENTS = ("materiality", "certainty", "scope", "governance_relevance")
_COMPONENT_SET = frozenset(_COMPONENTS)
_FORMAL_COMPONENTS = frozenset(("scope", "governance_relevance"))
_AUDIT_ONLY_COMPONENTS = frozenset(("materiality", "certainty"))
_SCOREABLE_CATEGORIES = frozenset(PAYLOAD_FIELDS)
_FORBIDDEN_KEY_TOKENS = frozenset(("importance", "quality", "coverage", "cap", "impact"))


class RubricComponentProposal(BaseModel):
    """One evidence-bound candidate for an existing discrete rubric anchor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    component: ComponentName
    anchor_id: str = Field(min_length=1, max_length=32)
    supporting_field_paths: tuple[str, ...] = Field(min_length=1)
    supporting_evidence_ids: tuple[str, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1, max_length=1000)


class RubricDirectionProposal(BaseModel):
    """A direction candidate; its target dimension remains code/rubric-derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    direction: Direction
    supporting_field_paths: tuple[str, ...] = Field(min_length=1)
    supporting_evidence_ids: tuple[str, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1, max_length=1000)


class RubricProposal(BaseModel):
    """The complete model candidate; exactly four components are checked by the validator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_version: ProposalVersion = "rubric_proposal.v1"
    analysis_id: str = Field(min_length=1)
    rubric_version: Literal["rubric_v1"] = "rubric_v1"
    component_proposals: tuple[RubricComponentProposal, ...]
    direction_proposal: RubricDirectionProposal


class RubricProposalRejection(BaseModel):
    """A stable, non-payload-bearing reason why a proposal was rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: RejectionCode
    location: str = Field(min_length=1)
    message: str = Field(min_length=1, max_length=500)


class RubricProposalValidation(BaseModel):
    """Validation outcome separating formal candidates from audit-only candidates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    accepted: bool
    proposal: RubricProposal | None = None
    formally_adoptable_components: tuple[RubricComponentProposal, ...] = ()
    audit_only_components: tuple[RubricComponentProposal, ...] = ()
    formally_adoptable_direction: RubricDirectionProposal | None = None
    rejections: tuple[RubricProposalRejection, ...] = ()

    @model_validator(mode="after")
    def accepted_and_rejected_shapes_are_disjoint(self) -> RubricProposalValidation:
        if self.accepted:
            if self.proposal is None or self.rejections:
                raise ValueError("accepted validation requires a proposal and no rejections")
            if len(self.formally_adoptable_components) != 2:
                raise ValueError("accepted validation requires two formally adoptable components")
            if len(self.audit_only_components) != 2:
                raise ValueError("accepted validation requires two audit-only components")
            if self.formally_adoptable_direction is None:
                raise ValueError("accepted validation requires a formally adoptable direction")
        elif (
            self.proposal is not None
            or self.formally_adoptable_components
            or self.audit_only_components
            or self.formally_adoptable_direction is not None
            or not self.rejections
        ):
            raise ValueError("rejected validation may expose only rejection records")
        return self


def _pointer(parent: str, child: str | int) -> str:
    escaped = str(child).replace("~", "~0").replace("/", "~1")
    return f"{parent}/{escaped}" if parent else f"/{escaped}"


def _key_is_forbidden(key: object) -> bool:
    normalized = str(key).lower().replace("-", "_").replace(" ", "_")
    tokens = tuple(part for part in normalized.split("_") if part)
    if any(token in _FORBIDDEN_KEY_TOKENS for token in tokens):
        return True
    return ("final" in tokens or "total" in tokens) and "score" in tokens


def _forbidden_key_rejections(value: object, location: str = "") -> list[RubricProposalRejection]:
    rejections: list[RubricProposalRejection] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            child_location = _pointer(location, str(key))
            if _key_is_forbidden(key):
                rejections.append(
                    RubricProposalRejection(
                        code="FORBIDDEN_KEY",
                        location=child_location,
                        message="model proposal contains a deterministic-score-owned field",
                    )
                )
            rejections.extend(_forbidden_key_rejections(child, child_location))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, child in enumerate(value):
            rejections.extend(_forbidden_key_rejections(child, _pointer(location, index)))
    return rejections


def _schema_rejections(error: ValidationError) -> list[RubricProposalRejection]:
    return [
        RubricProposalRejection(
            code="SCHEMA_INVALID",
            location="/" + "/".join(str(part) for part in item["loc"]),
            message=f"proposal schema violation: {item['type']}",
        )
        for item in error.errors(include_url=False, include_context=False, include_input=False)
    ]


def _verified_evidence_for_fact(fact: Fact[Any], fact_path: str) -> tuple[Evidence, ...]:
    if fact.value_normalized is None or fact.missing_reason is not None or not fact.evidence:
        return ()
    evidence = tuple(
        item
        for item in fact.evidence
        if item.field_path == fact_path and item.locatable and item.sufficient
    )
    if len(evidence) != len(fact.evidence):
        return ()
    return evidence


def _collect_verified_paths(
    value: object,
    path: str,
) -> tuple[dict[str, frozenset[str]], Counter[str]]:
    """Collect verified Fact paths and evidence IDs, including valid composite paths."""

    if isinstance(value, Fact):
        evidence = _verified_evidence_for_fact(value, path)
        ids = frozenset(item.evidence_id for item in evidence)
        return ({path: ids} if ids else {}, Counter(item.evidence_id for item in evidence))
    if isinstance(value, (Evidence, SourceValue, DerivedValue)):
        return {}, Counter()
    if not isinstance(value, BaseModel):
        return {}, Counter()

    paths: dict[str, frozenset[str]] = {}
    counts: Counter[str] = Counter()
    direct_child_validity: list[bool] = []
    direct_child_ids: set[str] = set()
    for field_name in type(value).model_fields:
        child = getattr(value, field_name)
        if isinstance(child, (Fact, BaseModel)) and not isinstance(
            child, (Evidence, SourceValue, DerivedValue)
        ):
            child_path = _pointer(path, field_name)
            child_paths, child_counts = _collect_verified_paths(child, child_path)
            paths.update(child_paths)
            counts.update(child_counts)
            direct_child_validity.append(child_path in child_paths)
            direct_child_ids.update(child_paths.get(child_path, ()))

    # Composite payload leaves such as key_dates/price_or_range may be cited only when
    # every direct fact/model child is verified.  The payload root itself is never a field.
    if path != "/payload" and direct_child_validity and all(direct_child_validity):
        paths[path] = frozenset(direct_child_ids)
    return paths, counts


def _analysis_evidence_index(
    analysis: AnalysisOutput,
) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]], frozenset[str]]:
    verified_paths, id_counts = _collect_verified_paths(analysis.payload, "/payload")
    evidence_paths: defaultdict[str, set[str]] = defaultdict(set)
    for path, evidence_ids in verified_paths.items():
        for evidence_id in evidence_ids:
            evidence_paths[evidence_id].add(path)

    category_ids: set[str] = set()
    for evidence in analysis.category_evidence:
        id_counts[evidence.evidence_id] += 1
        if (
            evidence.field_path == "/predicted_category"
            and evidence.locatable
            and evidence.sufficient
        ):
            category_ids.add(evidence.evidence_id)
            evidence_paths[evidence.evidence_id].add("/predicted_category")
    if category_ids:
        verified_paths["/predicted_category"] = frozenset(category_ids)

    duplicate_ids = frozenset(evidence_id for evidence_id, count in id_counts.items() if count > 1)
    return (
        verified_paths,
        {key: frozenset(paths) for key, paths in evidence_paths.items()},
        duplicate_ids,
    )


def _reference_rejections(
    *,
    field_paths: tuple[str, ...],
    evidence_ids: tuple[str, ...],
    location: str,
    category: str,
    verified_paths: Mapping[str, frozenset[str]],
    evidence_paths: Mapping[str, frozenset[str]],
    duplicate_analysis_evidence_ids: frozenset[str],
    allow_category_path: bool,
) -> list[RubricProposalRejection]:
    rejections: list[RubricProposalRejection] = []
    duplicate_fields = {item for item, count in Counter(field_paths).items() if count > 1}
    duplicate_evidence = {item for item, count in Counter(evidence_ids).items() if count > 1}
    for item in sorted(duplicate_fields):
        rejections.append(
            RubricProposalRejection(
                code="DUPLICATE_REFERENCE",
                location=f"{location}/supporting_field_paths",
                message=f"duplicate supporting field path: {item}",
            )
        )
    for item in sorted(duplicate_evidence):
        rejections.append(
            RubricProposalRejection(
                code="DUPLICATE_REFERENCE",
                location=f"{location}/supporting_evidence_ids",
                message=f"duplicate supporting evidence id: {item}",
            )
        )

    allowed_top_fields = PAYLOAD_FIELDS[category]
    proposed_evidence = set(evidence_ids)
    for field_path in field_paths:
        parts = field_path.split("/")
        allowed = (
            allow_category_path and field_path == "/predicted_category"
        ) or (
            len(parts) >= 3
            and parts[0] == ""
            and parts[1] == "payload"
            and parts[2] in allowed_top_fields
        )
        if not allowed:
            rejections.append(
                RubricProposalRejection(
                    code="FIELD_PATH_NOT_ALLOWED",
                    location=f"{location}/supporting_field_paths",
                    message=f"field path is outside the rubric/category whitelist: {field_path}",
                )
            )
        elif field_path not in verified_paths:
            rejections.append(
                RubricProposalRejection(
                    code="FIELD_NOT_VALIDATED",
                    location=f"{location}/supporting_field_paths",
                    message=f"field path is not a present, evidence-validated fact: {field_path}",
                )
            )
        elif not (verified_paths[field_path] & proposed_evidence):
            rejections.append(
                RubricProposalRejection(
                    code="EVIDENCE_PATH_MISMATCH",
                    location=location,
                    message=f"field path has no matching proposed evidence: {field_path}",
                )
            )

    proposed_paths = set(field_paths)
    for evidence_id in evidence_ids:
        if evidence_id in duplicate_analysis_evidence_ids:
            rejections.append(
                RubricProposalRejection(
                    code="EVIDENCE_ID_NOT_VALIDATED",
                    location=f"{location}/supporting_evidence_ids",
                    message=f"evidence id is not unique in the analysis: {evidence_id}",
                )
            )
        elif evidence_id not in evidence_paths:
            rejections.append(
                RubricProposalRejection(
                    code="EVIDENCE_ID_NOT_VALIDATED",
                    location=f"{location}/supporting_evidence_ids",
                    message=f"evidence id is not locatable and sufficient: {evidence_id}",
                )
            )
        elif not (evidence_paths[evidence_id] & proposed_paths):
            rejections.append(
                RubricProposalRejection(
                    code="EVIDENCE_PATH_MISMATCH",
                    location=f"{location}/supporting_evidence_ids",
                    message=f"evidence id does not support a proposed field path: {evidence_id}",
                )
            )
    return rejections


def _rejected(rejections: list[RubricProposalRejection]) -> RubricProposalValidation:
    return RubricProposalValidation(accepted=False, rejections=tuple(rejections))


def validate_rubric_proposal(
    proposal: RubricProposal | Mapping[str, object],
    analysis: AnalysisOutput,
    rubric: RubricConfig,
) -> RubricProposalValidation:
    """Validate an untrusted proposal without ever calculating an official score.

    A valid result exposes only ``scope`` and ``governance_relevance`` as formally
    adoptable components.  ``materiality`` and ``certainty`` remain audit-only even
    when valid, while direction is formally adoptable after the same evidence checks.
    Invalid input is returned as auditable rejection records rather than being silently
    ignored or partially adopted.
    """

    raw: object = (
        proposal.model_dump(mode="python")
        if isinstance(proposal, RubricProposal)
        else proposal
    )
    forbidden = _forbidden_key_rejections(raw)
    if forbidden:
        return _rejected(forbidden)

    try:
        parsed = (
            proposal
            if isinstance(proposal, RubricProposal)
            else RubricProposal.model_validate(proposal)
        )
    except ValidationError as error:
        return _rejected(_schema_rejections(error))

    rejections: list[RubricProposalRejection] = []
    if parsed.analysis_id != analysis.analysis_id:
        rejections.append(
            RubricProposalRejection(
                code="ANALYSIS_ID_MISMATCH",
                location="/analysis_id",
                message="proposal does not reference the supplied immutable analysis",
            )
        )
    if parsed.rubric_version != rubric.version:
        rejections.append(
            RubricProposalRejection(
                code="RUBRIC_VERSION_MISMATCH",
                location="/rubric_version",
                message="proposal does not reference the supplied rubric version",
            )
        )
    if not (
        analysis.validation.schema_valid
        and analysis.validation.business_rules_valid
        and analysis.validation.evidence_valid
    ):
        rejections.append(
            RubricProposalRejection(
                code="ANALYSIS_NOT_VALIDATED",
                location="/analysis_id",
                message=(
                    "semantic rubric proposals require a schema/business/evidence-validated "
                    "analysis"
                ),
            )
        )

    category = str(analysis.predicted_category)
    if category not in _SCOREABLE_CATEGORIES or analysis.payload is None:
        rejections.append(
            RubricProposalRejection(
                code="CATEGORY_NOT_SCOREABLE",
                location="/analysis_id",
                message="analysis category has no executable rubric proposal contract",
            )
        )
        return _rejected(rejections)

    component_names = tuple(item.component for item in parsed.component_proposals)
    if len(component_names) != 4 or set(component_names) != _COMPONENT_SET:
        rejections.append(
            RubricProposalRejection(
                code="COMPONENT_SET_INVALID",
                location="/component_proposals",
                message="proposal must contain each of the four rubric components exactly once",
            )
        )

    verified_paths, evidence_paths, duplicate_analysis_ids = _analysis_evidence_index(analysis)
    category_rubric = rubric.categories[category]
    for index, component in enumerate(parsed.component_proposals):
        location = f"/component_proposals/{index}"
        anchors = category_rubric.components[component.component].anchors
        if component.anchor_id not in anchors:
            rejections.append(
                RubricProposalRejection(
                    code="INVALID_ANCHOR",
                    location=f"{location}/anchor_id",
                    message=(
                        f"anchor is not defined at /categories/{category}/components/"
                        f"{component.component}/anchors/{component.anchor_id}"
                    ),
                )
            )
        rejections.extend(
            _reference_rejections(
                field_paths=component.supporting_field_paths,
                evidence_ids=component.supporting_evidence_ids,
                location=location,
                category=category,
                verified_paths=verified_paths,
                evidence_paths=evidence_paths,
                duplicate_analysis_evidence_ids=duplicate_analysis_ids,
                allow_category_path=False,
            )
        )

    rejections.extend(
        _reference_rejections(
            field_paths=parsed.direction_proposal.supporting_field_paths,
            evidence_ids=parsed.direction_proposal.supporting_evidence_ids,
            location="/direction_proposal",
            category=category,
            verified_paths=verified_paths,
            evidence_paths=evidence_paths,
            duplicate_analysis_evidence_ids=duplicate_analysis_ids,
            allow_category_path=True,
        )
    )
    if rejections:
        return _rejected(rejections)

    formal = tuple(
        item for item in parsed.component_proposals if item.component in _FORMAL_COMPONENTS
    )
    audit_only = tuple(
        item for item in parsed.component_proposals if item.component in _AUDIT_ONLY_COMPONENTS
    )
    return RubricProposalValidation(
        accepted=True,
        proposal=parsed,
        formally_adoptable_components=formal,
        audit_only_components=audit_only,
        formally_adoptable_direction=parsed.direction_proposal,
    )
