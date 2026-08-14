"""Reference-based LIVE quality evaluation for the AI-prelabel corpus.

The JSONL contracts deliberately keep reference annotations and predictions apart.
Gold rows contain only PDF-derived annotations.  Prediction rows contain the raw
``AnalysisOutput`` object plus immutable run metadata; ``schema_valid`` is derived by
parsing that object with the production Pydantic discriminator and is never accepted
as an input claim.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.domain.enums import AnnouncementCategory, MissingReason
from app.domain.extraction import AnalysisOutput, analysis_output_adapter
from app.domain.scoring import ScoreArtifact

CORE_CATEGORIES = (
    AnnouncementCategory.EARNINGS_FORECAST,
    AnnouncementCategory.MAJOR_CONTRACT,
    AnnouncementCategory.DIVIDEND_DISTRIBUTION,
    AnnouncementCategory.OWNERSHIP_CHANGE,
)
SplitName = Literal["dev", "frozen_test"]
FieldKind = Literal[
    "cny_amount",
    "ratio",
    "shares",
    "shares_per_10",
    "decimal",
    "date",
    "enum",
    "string",
    "string_list",
]
JsonFieldValue = str | int | float | bool | tuple[str, ...] | None

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FIELD_PATH_RE = re.compile(r"^/(?:[^/~]|~[01])+(?:/(?:[^/~]|~[01])+)*$")
_NUMERIC_TOLERANCES: dict[str, Decimal] = {
    "cny_amount": Decimal("1"),
    "ratio": Decimal("0.0001"),
    "shares": Decimal("0.0001"),
    "shares_per_10": Decimal("0.0001"),
    "decimal": Decimal("0"),
}

_UNIT_TOLERANCES: dict[str, Decimal] = {
    "CNY_yuan": Decimal("1"),
    "ratio": Decimal("0.0001"),
    "share": Decimal("0.0001"),
    "share_per_10": Decimal("0.0001"),
    "CNY_per_10_shares": Decimal("0.0001"),
    "CNY_per_share": Decimal("0.0001"),
}


class ReferenceEvidence(BaseModel):
    """Frozen PDF evidence approved by the AI-prelabel reference process."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    page: int = Field(ge=1)
    evidence_text: str = Field(min_length=1, max_length=2000)
    source_text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    locatable: bool = True
    sufficient: bool = True


class GoldField(BaseModel):
    """One frozen field reference; missing values remain different from zero."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value_normalized: JsonFieldValue
    unit: str | None
    kind: FieldKind
    applicable: bool = True
    key_field: bool = True
    missing_reason: MissingReason | None = None
    evidence: tuple[ReferenceEvidence, ...] = ()
    supported_alternatives: tuple[ReferenceEvidence, ...] = ()

    @model_validator(mode="after")
    def validate_missingness_and_evidence(self) -> GoldField:
        if self.value_normalized is None:
            if self.missing_reason is None:
                raise ValueError("a missing gold field requires missing_reason")
            if self.evidence or self.supported_alternatives:
                raise ValueError("a missing gold field cannot carry evidence")
        else:
            if not self.applicable:
                raise ValueError("a present gold field must be applicable")
            if self.missing_reason is not None:
                raise ValueError("a present gold field cannot carry missing_reason")
            if not any(item.locatable and item.sufficient for item in self.evidence):
                raise ValueError("a present gold field requires locatable sufficient evidence")
        if (
            self.kind == "string_list"
            and self.value_normalized is not None
            and not isinstance(self.value_normalized, tuple)
        ):
            raise ValueError("string_list values must be JSON arrays of strings")
        return self


class GoldClaim(BaseModel):
    """A permissible summary claim independently derived from the source PDF."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    supporting_field_paths: tuple[str, ...] = Field(min_length=1)
    evidence: tuple[ReferenceEvidence, ...] = Field(min_length=1)
    supported: bool = True

    @model_validator(mode="after")
    def validate_paths_and_evidence(self) -> GoldClaim:
        if any(_FIELD_PATH_RE.fullmatch(path) is None for path in self.supporting_field_paths):
            raise ValueError("claim field paths must be JSON Pointer paths")
        if self.supported and not any(item.locatable and item.sufficient for item in self.evidence):
            raise ValueError("a supported gold claim requires locatable sufficient evidence")
        return self


class GoldRecord(BaseModel):
    """One PDF-only AI-prelabel annotation row."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str = Field(min_length=1)
    split: SplitName
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    issuer_group: str = Field(min_length=1)
    revision_group: str = Field(min_length=1)
    normalized_template_family: str = Field(min_length=1)
    annotation_status: Literal["ai_prelabel"]
    annotation_version: str = Field(min_length=1)
    gold_category: Annotated[AnnouncementCategory, Field()]
    fields: dict[str, GoldField]
    claims: tuple[GoldClaim, ...] = ()
    rubric_components: dict[str, int] = Field(default_factory=dict)
    direction: Literal["positive", "negative", "neutral", "mixed", "uncertain"] | None = None

    @model_validator(mode="after")
    def validate_reference_contract(self) -> GoldRecord:
        if self.gold_category not in CORE_CATEGORIES:
            raise ValueError("formal gold_category must be one of the four core categories")
        if not self.fields:
            raise ValueError("gold record must register its evaluated field universe")
        if any(_FIELD_PATH_RE.fullmatch(path) is None for path in self.fields):
            raise ValueError("gold field keys must be JSON Pointer paths")
        claim_texts = [_normalize_text(item.text) for item in self.claims]
        if len(claim_texts) != len(set(claim_texts)):
            raise ValueError("duplicate normalized claim text in one gold record")
        unknown_paths = {
            path
            for claim in self.claims
            for path in claim.supporting_field_paths
            if path not in self.fields
        }
        if unknown_paths:
            raise ValueError(f"gold claims reference unregistered fields: {sorted(unknown_paths)}")
        if self.rubric_components:
            if set(self.rubric_components) != {
                "materiality",
                "certainty",
                "scope",
                "governance_relevance",
            }:
                raise ValueError("rubric_components must contain exactly four frozen components")
            if any(value not in {0, 25, 50, 75, 100} for value in self.rubric_components.values()):
                raise ValueError("rubric component values must use frozen discrete anchors")
            if self.direction is None:
                raise ValueError("rubric-annotated records require direction")
        return self


class RunMetadata(BaseModel):
    """Frozen identity of the exact model and evaluation configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    tested_at: datetime
    run_mode: Literal["live", "replay"]
    prompt_version: str = Field(min_length=1)
    system_prompt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_version: str = Field(min_length=1)
    schema_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    rubric_version: str = Field(min_length=1)
    rubric_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    dataset_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def tested_at_has_timezone(self) -> RunMetadata:
        if self.tested_at.tzinfo is None or self.tested_at.utcoffset() is None:
            raise ValueError("tested_at must include a timezone")
        return self


class PredictionRecord(BaseModel):
    """Raw model output envelope; no caller-supplied schema-valid flag is accepted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run: RunMetadata
    repair_count: int = Field(ge=0, le=1)
    analysis: object
    schema_error: str | None = None
    score_artifact: object | None = None


class EvidenceAdjudicationEntry(BaseModel):
    """A post-prediction semantic review bound to one immutable evidence span."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str = Field(min_length=1)
    field_path: str = Field(pattern=r"^/(?:[^/~]|~[01])+(?:/(?:[^/~]|~[01])+)*$")
    page: int = Field(ge=1)
    source_text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    supported: bool
    reason: str = Field(min_length=1, max_length=500)


class EvidenceAdjudicationSet(BaseModel):
    """Frozen AI semantic adjudication; it never changes reference field values."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal["ai-evidence-adjudication-v1"]
    annotator_kind: Literal["AI_semantic_adjudication"]
    split: Literal["frozen_test"]
    run_id: str = Field(min_length=1)
    prediction_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    split_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    frozen_labels_unchanged: Literal[True]
    protocol: str = Field(min_length=1, max_length=1000)
    entries: tuple[EvidenceAdjudicationEntry, ...]

    @model_validator(mode="after")
    def unique_evidence_spans(self) -> EvidenceAdjudicationSet:
        keys = [
            (
                item.record_id,
                item.field_path,
                item.page,
                item.source_text_hash,
                item.evidence_text_sha256,
            )
            for item in self.entries
        ]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate evidence adjudication span")
        return self


class ProportionMetric(BaseModel):
    model_config = ConfigDict(frozen=True)

    successes: int = Field(ge=0)
    total: int = Field(ge=0)
    rate: float | None
    wilson_95: tuple[float, float] | None


class PRFCounts(BaseModel):
    model_config = ConfigDict(frozen=True)

    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    fn: int = Field(ge=0)
    precision: float
    recall: float
    f1: float
    precision_wilson_95: tuple[float, float] | None
    recall_wilson_95: tuple[float, float] | None


class FieldMetricSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    micro: PRFCounts
    macro_precision: float
    macro_recall: float
    macro_f1: float


class QualityEvaluationReport(BaseModel):
    """Machine-readable report with every metric denominator and raw count."""

    model_config = ConfigDict(frozen=True)

    report_version: Literal["ai_prelabel_quality_v1"] = "ai_prelabel_quality_v1"
    reference_standard: Literal["AI预标注评测集"] = "AI预标注评测集"
    split: SplitName
    record_count: int
    run: RunMetadata
    schema_valid: ProportionMetric
    classification_macro_f1: float
    classification_by_class: dict[str, PRFCounts]
    abstention: ProportionMetric
    key_fields: FieldMetricSummary
    key_fields_by_class: dict[str, FieldMetricSummary]
    per_field: dict[str, PRFCounts]
    numeric_accuracy: ProportionMetric
    evidence_support: ProportionMetric
    evidence_adjudication: dict[str, object]
    unsupported_fact_rate: ProportionMetric
    scoring_agreement: dict[str, object]
    invalid_record_ids: tuple[str, ...]
    gate_results: dict[str, bool]


class _PredictedFact(BaseModel):
    model_config = ConfigDict(frozen=True)

    value_normalized: object
    unit: str | None
    evidence: tuple[Mapping[str, object], ...]


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_jsonl(path: Path) -> list[object]:
    rows: list[object] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw_line.strip():
            continue
        try:
            rows.append(json.loads(raw_line, object_pairs_hook=_reject_duplicate_keys))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
    if not rows:
        raise ValueError(f"{path}: JSONL contains no records")
    return rows


def load_gold_jsonl(path: Path, *, require_formal_shape: bool = True) -> tuple[GoldRecord, ...]:
    """Load and validate an AI-prelabel JSONL file.

    Formal shape means exactly 40 unique records, 20 per split and exactly five
    records per core category in each split.  Group leakage and duplicate hashes are
    rejected even when ``require_formal_shape`` is disabled for unit-sized fixtures.
    """

    records: list[GoldRecord] = []
    for line_number, raw in enumerate(_load_jsonl(path), 1):
        try:
            records.append(GoldRecord.model_validate(raw))
        except ValidationError as exc:
            raise ValueError(f"{path}:{line_number}: invalid gold row: {exc}") from exc
    validate_gold_corpus(records, require_formal_shape=require_formal_shape)
    return tuple(records)


def load_gold_jsonl_files(
    paths: Iterable[Path], *, rubric_sidecar: Path | None = None
) -> tuple[GoldRecord, ...]:
    """Load per-category annotation shards as one strict formal corpus."""

    records: tuple[GoldRecord, ...] = tuple(
        record
        for path in paths
        for record in load_gold_jsonl(path, require_formal_shape=False)
    )
    if rubric_sidecar is not None:
        sidecar = json.loads(
            rubric_sidecar.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
        if not isinstance(sidecar, dict) or sidecar.get("version") != "ai-prelabel-v1":
            raise ValueError("rubric sidecar must use frozen ai-prelabel-v1")
        raw_items = sidecar.get("records")
        if not isinstance(raw_items, dict):
            raise ValueError("rubric sidecar records must be an object")
        known_ids = {record.record_id for record in records}
        unknown_ids = sorted(set(raw_items) - known_ids)
        if unknown_ids:
            raise ValueError(f"rubric sidecar contains unknown record IDs: {unknown_ids}")
        updated: list[GoldRecord] = []
        for record in records:
            item = raw_items.get(record.record_id)
            if item is None:
                updated.append(record)
                continue
            if not isinstance(item, dict):
                raise ValueError(f"rubric sidecar row {record.record_id} must be an object")
            candidate = record.model_copy(
                update={
                    "rubric_components": item.get("rubric_components", {}),
                    "direction": item.get("direction"),
                }
            )
            candidate = GoldRecord.model_validate(candidate.model_dump(mode="json"))
            if record.rubric_components and (
                record.rubric_components != candidate.rubric_components
                or record.direction != candidate.direction
            ):
                raise ValueError(f"rubric sidecar conflicts with inline row {record.record_id}")
            updated.append(candidate)
        records = tuple(updated)
    validate_gold_corpus(records, require_formal_shape=True)
    return records


def load_prediction_jsonl(path: Path) -> tuple[PredictionRecord, ...]:
    """Load prediction envelopes without trusting any self-reported validity/support."""

    records: list[PredictionRecord] = []
    for line_number, raw in enumerate(_load_jsonl(path), 1):
        try:
            records.append(PredictionRecord.model_validate(raw))
        except ValidationError as exc:
            raise ValueError(f"{path}:{line_number}: invalid prediction row: {exc}") from exc
    _reject_duplicate_values((item.record_id for item in records), "prediction record_id")
    _reject_duplicate_values((item.content_sha256 for item in records), "prediction content hash")
    if len({item.run for item in records}) != 1:
        raise ValueError("prediction rows must use one exact frozen run metadata object")
    return tuple(records)


def load_evidence_adjudication(path: Path) -> EvidenceAdjudicationSet:
    """Load an immutable, prediction-bound semantic evidence review sidecar."""

    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
        return EvidenceAdjudicationSet.model_validate(raw)
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        raise ValueError(f"{path}: invalid evidence adjudication: {exc}") from exc


def validate_gold_corpus(
    records: Iterable[GoldRecord], *, require_formal_shape: bool = True
) -> None:
    """Reject duplicate identity/content and dev/test group leakage."""

    rows = tuple(records)
    _reject_duplicate_values((item.record_id for item in rows), "gold record_id")
    _reject_duplicate_values((item.content_sha256 for item in rows), "gold content hash")
    annotation_versions = {item.annotation_version for item in rows}
    if len(annotation_versions) != 1:
        raise ValueError("gold corpus must use one frozen annotation_version")

    group_splits: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for item in rows:
        group_key = (
            item.issuer_group,
            item.revision_group,
            item.normalized_template_family,
        )
        group_splits[group_key].add(item.split)
    leaking = [group for group, splits in group_splits.items() if len(splits) > 1]
    if leaking:
        raise ValueError(f"dev/frozen group leakage detected: {leaking}")

    issuer_splits: dict[str, set[str]] = defaultdict(set)
    for item in rows:
        issuer_splits[item.issuer_group].add(item.split)
    leaking_issuers = sorted(
        issuer for issuer, splits in issuer_splits.items() if len(splits) > 1
    )
    if leaking_issuers:
        raise ValueError(f"dev/frozen issuer leakage detected: {leaking_issuers}")

    if not require_formal_shape:
        return
    if len(rows) != 40:
        raise ValueError(f"formal AI-prelabel corpus requires 40 records, got {len(rows)}")
    for split in ("dev", "frozen_test"):
        split_rows = [item for item in rows if item.split == split]
        if len(split_rows) != 20:
            raise ValueError(f"formal split {split} requires 20 records, got {len(split_rows)}")
        counts = Counter(item.gold_category for item in split_rows)
        for category in CORE_CATEGORIES:
            if counts[category] != 5:
                raise ValueError(
                    f"formal split {split} requires 5 {category.value} records, "
                    f"got {counts[category]}"
                )
    missing_rubric = sorted(
        item.record_id
        for item in rows
        if not item.rubric_components or item.direction is None
    )
    if missing_rubric:
        raise ValueError(f"formal corpus is missing rubric prelabels: {missing_rubric}")


def evaluate_quality(
    gold_records: Iterable[GoldRecord],
    predictions: Iterable[PredictionRecord],
    *,
    split: SplitName = "frozen_test",
    require_formal_shape: bool = True,
    require_live: bool = True,
    evidence_adjudication: EvidenceAdjudicationSet | None = None,
) -> QualityEvaluationReport:
    """Evaluate an exact prediction run against a frozen AI-prelabel split.

    Wrong present values count as both field FP and FN.  Evidence support is kept
    separate from reference-value agreement: a different value can still be supported
    when its quoted PDF span is an independently registered sufficient span.  The
    frozen annotation may therefore register alternative supported evidence while
    keeping one canonical field value for agreement metrics.
    """

    gold_rows = tuple(gold_records)
    prediction_rows = tuple(predictions)
    validate_gold_corpus(gold_rows, require_formal_shape=require_formal_shape)
    if not prediction_rows:
        raise ValueError("prediction set is empty")
    _reject_duplicate_values((item.record_id for item in prediction_rows), "prediction record_id")
    _reject_duplicate_values(
        (item.content_sha256 for item in prediction_rows), "prediction content hash"
    )
    runs = {item.run for item in prediction_rows}
    if len(runs) != 1:
        raise ValueError("prediction rows must use one exact frozen run metadata object")
    run = next(iter(runs))
    if require_live and run.run_mode != "live":
        raise ValueError("formal quality metrics require a LIVE run; Replay cannot substitute")
    if evidence_adjudication is not None:
        if split != "frozen_test" or evidence_adjudication.split != split:
            raise ValueError("evidence adjudication is frozen_test-only")
        if evidence_adjudication.run_id != run.run_id:
            raise ValueError("evidence adjudication run_id does not match predictions")

    adjudication_index = _adjudication_index(evidence_adjudication)

    target_gold = {item.record_id: item for item in gold_rows if item.split == split}
    prediction_by_id = {item.record_id: item for item in prediction_rows}
    if set(target_gold) != set(prediction_by_id):
        missing = sorted(set(target_gold) - set(prediction_by_id))
        extra = sorted(set(prediction_by_id) - set(target_gold))
        raise ValueError(f"prediction/gold ID mismatch; missing={missing}, extra={extra}")
    for record_id, gold in target_gold.items():
        if prediction_by_id[record_id].content_sha256 != gold.content_sha256:
            raise ValueError(f"content hash mismatch for {record_id}")
    annotation_versions = {item.annotation_version for item in target_gold.values()}
    if run.dataset_version not in annotation_versions:
        raise ValueError("run dataset_version does not match frozen annotation_version")

    schema_successes = 0
    invalid_ids: list[str] = []
    parsed_by_id: dict[str, AnalysisOutput | None] = {}
    predicted_categories: dict[str, AnnouncementCategory] = {}
    facts_by_id: dict[str, dict[str, _PredictedFact]] = {}
    claims_by_id: dict[str, tuple[Mapping[str, object], ...]] = {}
    category_evidence_ids_by_id: dict[str, set[str]] = {}
    for record_id, prediction in prediction_by_id.items():
        parsed = _parse_analysis(prediction)
        parsed_by_id[record_id] = parsed
        if parsed is None:
            invalid_ids.append(record_id)
        else:
            schema_successes += 1
            _validate_analysis_run_binding(parsed, prediction)
        raw_mapping = prediction.analysis if isinstance(prediction.analysis, Mapping) else {}
        category_evidence_ids_by_id[record_id] = _category_evidence_ids(raw_mapping)
        predicted_categories[record_id] = _predicted_category(raw_mapping)
        if parsed is None:
            facts_by_id[record_id] = _collect_present_facts(raw_mapping)
            claims_by_id[record_id] = _collect_claims(raw_mapping)
        else:
            dumped = parsed.model_dump(mode="json")
            facts_by_id[record_id] = _collect_present_facts(dumped)
            claims_by_id[record_id] = _collect_claims(dumped)

    if evidence_adjudication is not None and require_formal_shape:
        _validate_adjudication_coverage(
            evidence_adjudication,
            target_gold,
            facts_by_id,
        )

    classification_by_class: dict[str, PRFCounts] = {}
    for category in CORE_CATEGORIES:
        tp = sum(
            gold.gold_category == category and predicted_categories[record_id] == category
            for record_id, gold in target_gold.items()
        )
        fp = sum(
            gold.gold_category != category and predicted_categories[record_id] == category
            for record_id, gold in target_gold.items()
        )
        fn = sum(
            gold.gold_category == category and predicted_categories[record_id] != category
            for record_id, gold in target_gold.items()
        )
        classification_by_class[category.value] = _prf_counts(tp, fp, fn)
    classification_macro_f1 = _mean(
        item.f1 for item in classification_by_class.values()
    )
    abstentions = sum(
        category in {AnnouncementCategory.OTHER, AnnouncementCategory.AMBIGUOUS}
        for category in predicted_categories.values()
    )

    total_field_counts = [0, 0, 0]
    per_field_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    per_class_counts: dict[str, list[int]] = {
        category.value: [0, 0, 0] for category in CORE_CATEGORIES
    }
    numeric_successes = 0
    numeric_total = 0
    evidence_successes = 0
    evidence_total = 0
    unsupported_count = 0
    unsupported_total = 0

    for record_id, gold in target_gold.items():
        predicted_facts = facts_by_id[record_id]
        supported_paths: set[str] = set()
        for path, candidate_fact in predicted_facts.items():
            reference = gold.fields.get(path)
            supported = reference is not None and _evidence_matches(
                (*reference.evidence, *reference.supported_alternatives),
                candidate_fact.evidence,
            )
            if not supported:
                supported = _adjudicated_evidence_support(
                    adjudication_index,
                    record_id,
                    path,
                    candidate_fact.evidence,
                )
            evidence_total += 1
            unsupported_total += 1
            if supported:
                evidence_successes += 1
                supported_paths.add(path)
            else:
                unsupported_count += 1

        for path, reference in gold.fields.items():
            if not reference.key_field:
                continue
            predicted_fact = predicted_facts.get(path)
            gold_present = reference.applicable and reference.value_normalized is not None
            predicted_present = predicted_fact is not None
            field_count = per_field_counts[path]
            class_count = per_class_counts[gold.gold_category.value]
            if gold_present:
                if predicted_fact is not None and _field_matches(reference, predicted_fact):
                    _increment_counts(total_field_counts, field_count, class_count, index=0)
                else:
                    _increment_counts(total_field_counts, field_count, class_count, index=2)
                    if predicted_present:
                        _increment_counts(total_field_counts, field_count, class_count, index=1)
                if _numeric_tolerance(reference) is not None:
                    numeric_total += 1
                    if predicted_fact is not None and _field_matches(reference, predicted_fact):
                        numeric_successes += 1
            elif predicted_present:
                _increment_counts(total_field_counts, field_count, class_count, index=1)

        for path in sorted(set(predicted_facts) - set(gold.fields)):
            # Common announcement facts are collection provenance, not category
            # payload extraction fields.  They are schema-validated separately and
            # must not dilute key-field precision or evidence denominators.
            if not path.startswith("/payload/"):
                continue
            field_count = per_field_counts[path]
            class_count = per_class_counts[gold.gold_category.value]
            _increment_counts(total_field_counts, field_count, class_count, index=1)

        for claim in claims_by_id[record_id]:
            unsupported_total += 1
            if not _claim_is_supported(
                gold,
                claim,
                predicted_facts,
                supported_paths,
                allowed_additional_evidence_ids=category_evidence_ids_by_id[record_id],
            ):
                unsupported_count += 1

    per_field = {
        path: _prf_counts(*counts) for path, counts in sorted(per_field_counts.items())
    }
    key_fields = _field_summary(total_field_counts, per_field.values())
    key_fields_by_class = {
        category: _field_summary(counts, (_prf_counts(*counts),))
        for category, counts in per_class_counts.items()
    }
    schema_metric = _proportion(schema_successes, len(target_gold))
    numeric_metric = _proportion(numeric_successes, numeric_total)
    evidence_metric = _proportion(evidence_successes, evidence_total)
    unsupported_metric = _proportion(unsupported_count, unsupported_total)
    scoring_agreement = _score_agreement(target_gold, prediction_by_id)
    gate_results = {
        "schema_valid_rate_gte_0_98": (schema_metric.rate or 0.0) >= 0.98,
        "classification_macro_f1_gte_0_85": classification_macro_f1 >= 0.85,
        "key_field_precision_gte_0_90": key_fields.micro.precision >= 0.90,
        "key_field_recall_gte_0_80": key_fields.micro.recall >= 0.80,
        "numeric_accuracy_gte_0_90": (numeric_metric.rate or 0.0) >= 0.90,
        "evidence_support_gte_0_90": (evidence_metric.rate or 0.0) >= 0.90,
        "unsupported_fact_rate_lte_0_05": (
            unsupported_metric.rate is not None and unsupported_metric.rate <= 0.05
        ),
    }
    return QualityEvaluationReport(
        split=split,
        record_count=len(target_gold),
        run=run,
        schema_valid=schema_metric,
        classification_macro_f1=classification_macro_f1,
        classification_by_class=classification_by_class,
        abstention=_proportion(abstentions, len(target_gold)),
        key_fields=key_fields,
        key_fields_by_class=key_fields_by_class,
        per_field=per_field,
        numeric_accuracy=numeric_metric,
        evidence_support=evidence_metric,
        evidence_adjudication={
            "applied": evidence_adjudication is not None,
            "version": evidence_adjudication.version if evidence_adjudication else None,
            "entry_count": len(evidence_adjudication.entries) if evidence_adjudication else 0,
            "supported_entries": (
                sum(item.supported for item in evidence_adjudication.entries)
                if evidence_adjudication
                else 0
            ),
            "prediction_sha256": (
                evidence_adjudication.prediction_sha256 if evidence_adjudication else None
            ),
        },
        unsupported_fact_rate=unsupported_metric,
        scoring_agreement=scoring_agreement,
        invalid_record_ids=tuple(sorted(invalid_ids)),
        gate_results=gate_results,
    )


def _score_agreement(
    gold: Mapping[str, GoldRecord],
    predictions: Mapping[str, PredictionRecord],
) -> dict[str, object]:
    """Report rubric implementation agreement; this has no pass/fail gate."""

    component_exact: dict[str, list[int]] = {
        name: [0, 0]
        for name in ("materiality", "certainty", "scope", "governance_relevance")
    }
    component_within_one: dict[str, list[int]] = {
        name: [0, 0] for name in component_exact
    }
    component_pairs: dict[str, list[tuple[int, int]]] = {
        name: [] for name in component_exact
    }
    direction_exact = [0, 0]
    direction_flips = 0
    importance_pairs: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for record_id, reference in gold.items():
        prediction = predictions.get(record_id)
        if prediction is None or not reference.rubric_components or reference.direction is None:
            continue
        try:
            artifact = ScoreArtifact.model_validate(prediction.score_artifact)
        except ValidationError:
            continue
        predicted_components: dict[str, int] = {
            decision.component: decision.score for decision in artifact.component_decisions
        }
        for name, expected in reference.rubric_components.items():
            actual = predicted_components.get(name)
            if actual not in {0, 25, 50, 75, 100}:
                continue
            component_exact[name][1] += 1
            component_within_one[name][1] += 1
            component_exact[name][0] += actual == expected
            component_within_one[name][0] += abs(actual - expected) <= 25
            component_pairs[name].append((expected, actual))
        actual_direction = artifact.direction_decision.direction.value
        direction_exact[1] += 1
        direction_exact[0] += actual_direction == reference.direction
        direction_flips += {
            actual_direction,
            reference.direction,
        } == {"positive", "negative"}
        if artifact.importance is not None:
            gold_importance = sum(
                Decimal(reference.rubric_components[name]) * weight
                for name, weight in {
                    "materiality": Decimal("0.45"),
                    "certainty": Decimal("0.25"),
                    "scope": Decimal("0.20"),
                    "governance_relevance": Decimal("0.10"),
                }.items()
            )
            importance_pairs[reference.gold_category.value].append(
                (float(gold_importance), float(artifact.importance))
            )
    any_scored = any(counts[1] for counts in component_exact.values())
    return {
        "status": "evaluated" if any_scored else "not_evaluated_score_artifact_not_attached",
        "interpretation": "rubric implementation agreement, not expert consensus",
        "component_exact": {
            name: {
                "successes": counts[0],
                "total": counts[1],
                "rate": counts[0] / counts[1] if counts[1] else None,
            }
            for name, counts in component_exact.items()
        },
        "component_within_one_anchor": {
            name: {
                "successes": counts[0],
                "total": counts[1],
                "rate": counts[0] / counts[1] if counts[1] else None,
            }
            for name, counts in component_within_one.items()
        },
        "component_quadratic_weighted_kappa": {
            name: _quadratic_weighted_kappa(pairs)
            for name, pairs in component_pairs.items()
        },
        "direction_exact": {
            "successes": direction_exact[0],
            "total": direction_exact[1],
            "rate": direction_exact[0] / direction_exact[1] if direction_exact[1] else None,
        },
        "direction_positive_negative_flips": direction_flips,
        "importance_spearman_by_class": {
            category.value: {
                "n": len(importance_pairs[category.value]),
                "rho": _spearman(importance_pairs[category.value]),
            }
            for category in CORE_CATEGORIES
        },
        "gate": None,
    }


def _quadratic_weighted_kappa(pairs: list[tuple[int, int]]) -> float | None:
    """Quadratic weighted kappa over the five frozen 0/25/.../100 anchors."""

    if not pairs:
        return None
    anchors = (0, 25, 50, 75, 100)
    index = {value: position for position, value in enumerate(anchors)}
    observed = sum(
        ((index[expected] - index[actual]) / 4) ** 2 for expected, actual in pairs
    ) / len(pairs)
    gold_counts = Counter(expected for expected, _actual in pairs)
    actual_counts = Counter(actual for _expected, actual in pairs)
    expected_disagreement = sum(
        (gold_counts[left] / len(pairs))
        * (actual_counts[right] / len(pairs))
        * (((index[left] - index[right]) / 4) ** 2)
        for left in anchors
        for right in anchors
    )
    if expected_disagreement == 0:
        return 1.0 if observed == 0 else None
    return 1 - observed / expected_disagreement


def _spearman(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 2:
        return None
    left = _average_ranks([item[0] for item in pairs])
    right = _average_ranks([item[1] for item in pairs])
    left_mean = sum(left) / len(left)
    right_mean = sum(right) / len(right)
    numerator = sum(
        (left_value - left_mean) * (right_value - right_mean)
        for left_value, right_value in zip(left, right, strict=True)
    )
    denominator = math.sqrt(
        sum((value - left_mean) ** 2 for value in left)
        * sum((value - right_mean) ** 2 for value in right)
    )
    return numerator / denominator if denominator else None


def _average_ranks(values: list[float]) -> list[float]:
    ordered = sorted(enumerate(values), key=lambda item: item[1])
    ranks = [0.0] * len(values)
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and ordered[end][1] == ordered[start][1]:
            end += 1
        rank = (start + 1 + end) / 2
        for position in range(start, end):
            ranks[ordered[position][0]] = rank
        start = end
    return ranks


def _reject_duplicate_values(values: Iterable[str], label: str) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        raise ValueError(f"duplicate {label}: {sorted(duplicates)}")


def _parse_analysis(prediction: PredictionRecord) -> AnalysisOutput | None:
    try:
        return analysis_output_adapter.validate_python(prediction.analysis)
    except ValidationError:
        return None


def _validate_analysis_run_binding(
    analysis: AnalysisOutput, prediction: PredictionRecord
) -> None:
    if analysis.announcement.content_sha256 != prediction.content_sha256:
        raise ValueError(f"analysis content hash mismatch for {prediction.record_id}")
    metadata = analysis.extraction_metadata
    expected = prediction.run
    checks = {
        "provider": (metadata.provider, expected.provider),
        "model_id": (metadata.model_id, expected.model_id),
        "tested_at": (metadata.tested_at, expected.tested_at),
        "run_mode": (metadata.run_mode, expected.run_mode),
        "prompt_version": (metadata.prompt_version, expected.prompt_version),
        "system_prompt_hash": (metadata.system_prompt_hash, expected.system_prompt_hash),
    }
    if not (
        expected.schema_version == "extraction.v2"
        and metadata.schema_version in {"extraction.v1", "extraction.v2"}
    ):
        checks["schema_version"] = (metadata.schema_version, expected.schema_version)
    mismatches = [name for name, values in checks.items() if values[0] != values[1]]
    if mismatches:
        raise ValueError(
            f"analysis/run metadata mismatch for {prediction.record_id}: {mismatches}"
        )


def _predicted_category(raw_analysis: Mapping[object, object]) -> AnnouncementCategory:
    value = raw_analysis.get("predicted_category")
    if not isinstance(value, str):
        return AnnouncementCategory.AMBIGUOUS
    try:
        return AnnouncementCategory(value)
    except ValueError:
        return AnnouncementCategory.AMBIGUOUS


def _escape_pointer_segment(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _collect_present_facts(value: object, path: str = "") -> dict[str, _PredictedFact]:
    result: dict[str, _PredictedFact] = {}
    if isinstance(value, Mapping):
        string_mapping = {str(key): item for key, item in value.items()}
        fact_keys = {"value_normalized", "unit", "evidence", "missing_reason"}
        if fact_keys.issubset(string_mapping):
            normalized = string_mapping["value_normalized"]
            if normalized is not None:
                evidence_value = string_mapping["evidence"]
                evidence: tuple[Mapping[str, object], ...] = ()
                if isinstance(evidence_value, list):
                    evidence = tuple(
                        item for item in evidence_value if isinstance(item, Mapping)
                    )
                unit_value = string_mapping["unit"]
                result[path] = _PredictedFact(
                    value_normalized=normalized,
                    unit=unit_value if isinstance(unit_value, str) else None,
                    evidence=evidence,
                )
            return result
        for key, child in string_mapping.items():
            if not path and key != "payload":
                continue
            child_path = f"{path}/{_escape_pointer_segment(key)}"
            result.update(_collect_present_facts(child, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            result.update(_collect_present_facts(child, f"{path}/{index}"))
    return result


def _collect_claims(value: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    raw = value.get("summary_claims")
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, Mapping))


def _category_evidence_ids(value: Mapping[str, object]) -> set[str]:
    raw = value.get("category_evidence")
    if not isinstance(raw, list):
        return set()
    return {
        evidence_id
        for item in raw
        if isinstance(item, Mapping)
        and isinstance((evidence_id := item.get("evidence_id")), str)
        and item.get("locatable") is True
    }


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _field_matches(reference: GoldField, prediction: _PredictedFact) -> bool:
    if reference.value_normalized is None:
        return False
    if prediction.unit != reference.unit:
        return False
    tolerance = _numeric_tolerance(reference)
    if tolerance is not None:
        expected = _as_decimal(reference.value_normalized)
        actual = _as_decimal(prediction.value_normalized)
        return (
            expected is not None
            and actual is not None
            and abs(actual - expected) <= tolerance
        )
    if reference.kind == "string_list":
        list_value = prediction.value_normalized
        if not isinstance(list_value, list):
            return False
        return tuple(list_value) == reference.value_normalized
    if reference.kind == "string":
        if not isinstance(reference.value_normalized, str) or not isinstance(
            prediction.value_normalized, str
        ):
            return False
        # Free text has no unique canonical wording. Accept a different normalized
        # expression only when the predicted fact has independently supported PDF
        # evidence for the same field; enum/date/identifier fields remain exact.
        return prediction.value_normalized == reference.value_normalized or _evidence_matches(
            (*reference.evidence, *reference.supported_alternatives),
            prediction.evidence,
        )
    return prediction.value_normalized == reference.value_normalized


def _numeric_tolerance(reference: GoldField) -> Decimal | None:
    """Resolve the frozen tolerance from semantic unit before generic JSON kind."""

    if reference.unit in _UNIT_TOLERANCES:
        return _UNIT_TOLERANCES[reference.unit]
    return _NUMERIC_TOLERANCES.get(reference.kind)


def _normalize_text(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split())


def _evidence_matches(
    references: tuple[ReferenceEvidence, ...],
    predictions: tuple[Mapping[str, object], ...],
) -> bool:
    for predicted in predictions:
        if predicted.get("locatable") is not True:
            continue
        page = predicted.get("page")
        text = predicted.get("evidence_text")
        source_hash = predicted.get("source_text_hash")
        if (
            not isinstance(page, int)
            or not isinstance(text, str)
            or not isinstance(source_hash, str)
        ):
            continue
        normalized_prediction = _normalize_text(text)
        for reference in references:
            if not (reference.locatable and reference.sufficient):
                continue
            if page != reference.page or source_hash != reference.source_text_hash:
                continue
            normalized_reference = _normalize_text(reference.evidence_text)
            if (
                normalized_prediction == normalized_reference
                or normalized_prediction in normalized_reference
                or normalized_reference in normalized_prediction
            ):
                return True
    return False


AdjudicationKey = tuple[str, str, int, str, str]


def _adjudication_index(
    adjudication: EvidenceAdjudicationSet | None,
) -> dict[AdjudicationKey, bool]:
    if adjudication is None:
        return {}
    return {
        (
            item.record_id,
            item.field_path,
            item.page,
            item.source_text_hash,
            item.evidence_text_sha256,
        ): item.supported
        for item in adjudication.entries
    }


def _validate_adjudication_coverage(
    adjudication: EvidenceAdjudicationSet,
    gold: Mapping[str, GoldRecord],
    facts: Mapping[str, Mapping[str, _PredictedFact]],
) -> None:
    """Require one exact semantic decision for every reference-unmatched fact."""

    registered = _adjudication_index(adjudication)
    required: set[AdjudicationKey] = set()
    available: set[AdjudicationKey] = set()
    for record_id, predicted_facts in facts.items():
        reference_record = gold[record_id]
        for path, fact in predicted_facts.items():
            reference = reference_record.fields.get(path)
            if reference is not None and _evidence_matches(
                (*reference.evidence, *reference.supported_alternatives),
                fact.evidence,
            ):
                continue
            for evidence in fact.evidence:
                page = evidence.get("page")
                text = evidence.get("evidence_text")
                source_hash = evidence.get("source_text_hash")
                if (
                    evidence.get("locatable") is True
                    and isinstance(page, int)
                    and isinstance(text, str)
                    and isinstance(source_hash, str)
                ):
                    available.add(
                        (
                            record_id,
                            path,
                            page,
                            source_hash,
                            hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        )
                    )
            fact_keys = {key for key in available if key[0] == record_id and key[1] == path}
            if not fact_keys.intersection(registered):
                raise ValueError(f"missing evidence adjudication for {record_id} {path}")
            required.update(fact_keys.intersection(registered))
    extras = sorted(set(registered) - available)
    if extras:
        raise ValueError(f"evidence adjudication contains spans absent from predictions: {extras}")
    if required != set(registered):
        raise ValueError("evidence adjudication contains a reference-matched or unused span")


def _adjudicated_evidence_support(
    adjudication: Mapping[AdjudicationKey, bool],
    record_id: str,
    field_path: str,
    predictions: tuple[Mapping[str, object], ...],
) -> bool:
    """Accept only a span whose exact identity received a positive semantic review."""

    for predicted in predictions:
        page = predicted.get("page")
        text = predicted.get("evidence_text")
        source_hash = predicted.get("source_text_hash")
        if (
            predicted.get("locatable") is not True
            or not isinstance(page, int)
            or not isinstance(text, str)
            or not isinstance(source_hash, str)
        ):
            continue
        key = (
            record_id,
            field_path,
            page,
            source_hash,
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
        if adjudication.get(key) is True:
            return True
    return False


def _claim_is_supported(
    gold: GoldRecord,
    predicted_claim: Mapping[str, object],
    predicted_facts: Mapping[str, _PredictedFact],
    supported_paths: set[str],
    *,
    allowed_additional_evidence_ids: set[str] | None = None,
) -> bool:
    text = predicted_claim.get("text")
    paths = predicted_claim.get("supporting_field_paths")
    evidence_ids = predicted_claim.get("evidence_ids")
    if (
        not isinstance(text, str)
        or not isinstance(paths, list)
        or not isinstance(evidence_ids, list)
    ):
        return False
    if not all(isinstance(path, str) for path in paths) or not all(
        isinstance(evidence_id, str) for evidence_id in evidence_ids
    ):
        return False
    predicted_paths = set(paths)
    if not predicted_paths or not predicted_paths.issubset(supported_paths):
        return False
    predicted_evidence_ids = {
        evidence_id
        for path in predicted_paths
        if path in predicted_facts
        for evidence in predicted_facts[path].evidence
        if isinstance((evidence_id := evidence.get("evidence_id")), str)
    }
    allowed_ids = predicted_evidence_ids | (allowed_additional_evidence_ids or set())
    if not set(evidence_ids).issubset(allowed_ids):
        return False
    # Production summaries are generated deterministically after typed extraction;
    # the model never authors this text. Their support depends on independently
    # supported cited facts/evidence and the benchmark prohibition, not exact prose.
    return predicted_claim.get("contains_benchmark_comparison") is False


def _increment_counts(*counts: list[int], index: int) -> None:
    for item in counts:
        item[index] += 1


def _wilson_interval(
    successes: int, total: int, z: float = 1.959963984540054
) -> tuple[float, float] | None:
    if total == 0:
        return None
    proportion = successes / total
    denominator = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / denominator
    margin = (
        z
        * math.sqrt(proportion * (1 - proportion) / total + z * z / (4 * total * total))
        / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _proportion(successes: int, total: int) -> ProportionMetric:
    return ProportionMetric(
        successes=successes,
        total=total,
        rate=successes / total if total else None,
        wilson_95=_wilson_interval(successes, total),
    )


def _prf_counts(tp: int, fp: int, fn: int) -> PRFCounts:
    precision_total = tp + fp
    recall_total = tp + fn
    precision = tp / precision_total if precision_total else 0.0
    recall = tp / recall_total if recall_total else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return PRFCounts(
        tp=tp,
        fp=fp,
        fn=fn,
        precision=precision,
        recall=recall,
        f1=f1,
        precision_wilson_95=_wilson_interval(tp, precision_total),
        recall_wilson_95=_wilson_interval(tp, recall_total),
    )


def _mean(values: Iterable[float]) -> float:
    rows = tuple(values)
    return sum(rows) / len(rows) if rows else 0.0


def _field_summary(
    counts: list[int], individual_metrics: Iterable[PRFCounts]
) -> FieldMetricSummary:
    metrics = tuple(
        item for item in individual_metrics if item.tp + item.fp + item.fn > 0
    )
    return FieldMetricSummary(
        micro=_prf_counts(*counts),
        macro_precision=_mean(item.precision for item in metrics),
        macro_recall=_mean(item.recall for item in metrics),
        macro_f1=_mean(item.f1 for item in metrics),
    )
