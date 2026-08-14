"""Blind, cache-free LIVE runner for the frozen AI-prelabel evaluation split.

Only record identity and immutable PDF hashes are read from the split file.  Source
metadata is recovered independently from SQLite and append-only CNINFO responses;
query categories and reference annotations are never inputs to classification or
extraction.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.adapters.llm.deepseek import (
    DeepSeekAuthenticationError,
    DeepSeekContractError,
    DeepSeekError,
    DeepSeekLLMAdapter,
    DeepSeekRequestError,
    DeepSeekTransportError,
)
from app.adapters.llm.prompts import build_messages
from app.config import PROJECT_ROOT, AppSettings, LLMSettings
from app.domain.enums import (
    AnnouncementCategory,
    ExtractionMethod,
    MissingReason,
    RevisionRelation,
    ScoreStatus,
)
from app.domain.extraction import (
    CommonAnnouncement,
    ExtractionMetadata,
    ValidationResult,
    analysis_output_adapter,
)
from app.domain.facts import Evidence, Fact, SourceValue
from app.live_llm import (
    is_full_contract_report,
    load_deepseek_local_profile,
    load_valid_contract_report,
)
from app.live_pipeline import parse_sign_date
from app.pipeline.classify import classify_announcement
from app.pipeline.extract import (
    EXTRACT_PROMPT_VERSION,
    ExtractionFailure,
    extract_with_adapter,
)
from app.pipeline.parse import ParsedDocument, locate_evidence, parse_pdf
from app.pipeline.score import align_analysis_validation, score_analysis
from app.quality_evaluation import PredictionRecord, RunMetadata, SplitName
from app.rubric import RubricConfig, load_rubric
from app.storage.db import build_engine, upgrade_database
from app.storage.models import Announcement, AnnouncementVersion, Artifact, ChunkGeneration
from app.storage.repository import Repository

DATASET_VERSION = "ai-prelabel-v1"
FORMAL_RUNNER_VERSION = "formal_live_blind_v1"


class SplitIdentity(BaseModel):
    """The complete information boundary permitted from a reference split."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecoveredSource(BaseModel):
    """Source data independently recovered without a manifest/query label."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str
    content_sha256: str
    version_id: str
    relative_path: str
    source_url: str
    pdf_url: str
    title: str
    issuer_code: str
    issuer_name: str
    publish_at: datetime
    raw_response_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    publish_at_source_record_path: str = Field(pattern=r"^/")


class CallTelemetry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: str
    provider_called: bool
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(ge=0)
    status: Literal["succeeded", "failed", "blocked_history"]


class FormalRecordTelemetry(BaseModel):
    """Secret-safe per-record operational metrics kept outside prediction payloads."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str
    predicted_category: str
    status: Literal["succeeded", "failed", "abstained"]
    error_code: str | None = None
    provider_calls: int = Field(ge=0)
    repair_count: int = Field(ge=0, le=1)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    provider_latency_ms: int = Field(ge=0)
    total_latency_ms: int = Field(ge=0)


class FormalEvaluationSummary(BaseModel):
    """No prompt, document text, response payload, cookie, or credential is allowed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary_version: Literal["formal_live_blind_v1"] = "formal_live_blind_v1"
    split: SplitName
    run: RunMetadata
    record_count: int = Field(ge=1)
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=0)
    abstained: int = Field(ge=0)
    provider_calls: int = Field(ge=0)
    repair_count: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    provider_latency_ms: int = Field(ge=0)
    records: tuple[FormalRecordTelemetry, ...]
    prediction_path: str


class HistoricalGenerationForbidden(RuntimeError):
    """A frozen record fingerprint has already been observed before this run."""


class RecordProcessingError(RuntimeError):
    """Secret-safe single-record failure retaining its blind classifier output."""

    def __init__(self, error_code: str, predicted_category: AnnouncementCategory) -> None:
        super().__init__(error_code)
        self.error_code = error_code
        self.predicted_category = predicted_category


class _RawRecord(NamedTuple):
    title: str
    issuer_code: str
    issuer_name: str
    publish_at: datetime
    raw_response_sha256: str
    publish_at_source_record_path: str


class _CallEvent(NamedTuple):
    telemetry: CallTelemetry
    fingerprint: str
    provider_call_id: str | None = None


class FrozenNoCacheAuditedAdapter(LLMAdapter):
    """Persist new responses, but fail closed on every prior request fingerprint."""

    def __init__(
        self,
        delegate: LLMAdapter,
        *,
        repository: Repository,
        data_dir: Path,
        history_probe: Callable[[str], bool] | None = None,
    ) -> None:
        self.delegate = delegate
        self.repository = repository
        self.data_dir = data_dir
        self._history_probe = history_probe or self._generation_exists
        self.events: list[_CallEvent] = []

    def mark(self) -> int:
        return len(self.events)

    def telemetry_since(self, mark: int) -> tuple[CallTelemetry, ...]:
        return tuple(item.telemetry for item in self.events[mark:])

    def fingerprints_since(self, mark: int) -> tuple[str, ...]:
        return tuple(item.fingerprint for item in self.events[mark:])

    def provider_call_ids_since(self, mark: int) -> tuple[str, ...]:
        return tuple(
            item.provider_call_id
            for item in self.events[mark:]
            if item.provider_call_id is not None
        )

    def complete(self, request: LLMRequest) -> LLMResponse:
        fingerprint = request.fingerprint()
        started = time.monotonic()
        if self._history_probe(fingerprint):
            self.events.append(
                _CallEvent(
                    CallTelemetry(
                        stage=request.stage,
                        provider_called=False,
                        latency_ms=_elapsed_ms(started),
                        status="blocked_history",
                    ),
                    fingerprint,
                )
            )
            raise HistoricalGenerationForbidden("historical generation fingerprint blocked")
        try:
            response = self.delegate.complete(request)
        except Exception:
            self.events.append(
                _CallEvent(
                    CallTelemetry(
                        stage=request.stage,
                        provider_called=True,
                        latency_ms=_elapsed_ms(started),
                        status="failed",
                    ),
                    fingerprint,
                )
            )
            raise
        if self._history_probe(fingerprint):
            self.events.append(
                _CallEvent(
                    CallTelemetry(
                        stage=request.stage,
                        provider_called=True,
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        latency_ms=response.latency_ms,
                        status="blocked_history",
                    ),
                    fingerprint,
                )
            )
            raise HistoricalGenerationForbidden("concurrent generation fingerprint blocked")
        persisted = self.repository.persist_model_generation(
            request,
            response,
            data_dir=self.data_dir,
        )
        self.events.append(
            _CallEvent(
                CallTelemetry(
                    stage=request.stage,
                    provider_called=True,
                    input_tokens=persisted.input_tokens,
                    output_tokens=persisted.output_tokens,
                    latency_ms=persisted.latency_ms,
                    status="succeeded",
                ),
                fingerprint,
            )
        )
        return persisted

    def _generation_exists(self, fingerprint: str) -> bool:
        with self.repository.engine.connect() as connection:
            found = connection.execute(
                select(ChunkGeneration.id)
                .where(ChunkGeneration.request_fingerprint == fingerprint)
                .limit(1)
            ).scalar_one_or_none()
        return found is not None


class ExperimentNoCacheAuditedAdapter(LLMAdapter):
    """Always call the provider and append a distinct experiment audit event."""

    def __init__(
        self,
        delegate: LLMAdapter,
        *,
        repository: Repository,
        data_dir: Path,
        experiment_id: str,
        execution_id: str | None = None,
        logical_input_hash: str,
        can_start_call: Callable[[], bool] | None = None,
        on_response: Callable[[LLMResponse], None] | None = None,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        self.delegate = delegate
        self.repository = repository
        self.data_dir = data_dir
        self.experiment_id = experiment_id
        self.execution_id = execution_id
        self.logical_input_hash = logical_input_hash
        self.can_start_call = can_start_call or (lambda: True)
        self.on_response = on_response or (lambda _response: None)
        self.on_failure = on_failure or (lambda: None)
        self.events: list[_CallEvent] = []

    def mark(self) -> int:
        return len(self.events)

    def telemetry_since(self, mark: int) -> tuple[CallTelemetry, ...]:
        return tuple(item.telemetry for item in self.events[mark:])

    def fingerprints_since(self, mark: int) -> tuple[str, ...]:
        return tuple(item.fingerprint for item in self.events[mark:])

    def provider_call_ids_since(self, mark: int) -> tuple[str, ...]:
        return tuple(
            item.provider_call_id
            for item in self.events[mark:]
            if item.provider_call_id is not None
        )

    def complete(self, request: LLMRequest) -> LLMResponse:
        if not self.can_start_call():
            raise RuntimeError("EXPERIMENT_BUDGET_STOPPED")
        fingerprint = request.fingerprint()
        started = time.monotonic()
        try:
            response = self.delegate.complete(request)
        except Exception:
            latency_ms = _elapsed_ms(started)
            provider_call_id = self.repository.record_provider_call_failure(
                experiment_id=self.experiment_id,
                execution_id=self.execution_id,
                logical_input_hash=self.logical_input_hash,
                request=request,
                provider="deepseek",
                model_id=request.model,
                latency_ms=latency_ms,
            )
            self.on_failure()
            self.events.append(
                _CallEvent(
                    CallTelemetry(
                        stage=request.stage,
                        provider_called=True,
                        latency_ms=latency_ms,
                        status="failed",
                    ),
                    fingerprint,
                    provider_call_id,
                )
            )
            raise
        provider_call_id = self.repository.record_provider_call(
            experiment_id=self.experiment_id,
            execution_id=self.execution_id,
            logical_input_hash=self.logical_input_hash,
            request=request,
            response=response,
            data_dir=self.data_dir,
        )
        self.on_response(response)
        self.events.append(
            _CallEvent(
                CallTelemetry(
                    stage=request.stage,
                    provider_called=True,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    latency_ms=response.latency_ms,
                    status="succeeded",
                ),
                fingerprint,
                provider_call_id,
            )
        )
        return response


class _ProviderCallBudget:
    """Small process-local cap for one explicitly named dev experiment."""

    def __init__(self, maximum: int) -> None:
        if maximum < 1:
            raise ValueError("experiment provider-call budget must be positive")
        self.maximum = maximum
        self.used = 0

    def can_start(self) -> bool:
        return self.used < self.maximum

    def succeeded(self, _response: LLMResponse) -> None:
        self.used += 1

    def failed(self) -> None:
        self.used += 1


def _validate_experiment_mode(
    split: SplitName,
    experiment_id: str | None,
    max_provider_calls: int,
    record_count: int,
) -> None:
    if experiment_id is None:
        return
    if split != "dev":
        raise ValueError("historical-generation bypass is restricted to dev experiments")
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", experiment_id) is None:
        raise ValueError("experiment_id must be a lowercase audit identifier")
    if max_provider_calls < record_count:
        raise ValueError("experiment call budget must allow at least one call per dev record")


def load_split_identities(path: Path, *, split: SplitName) -> tuple[SplitIdentity, ...]:
    """Read only identity/hash from a split, intentionally ignoring all label keys."""

    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("split file must contain an object")
    rows = raw.get(split)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"split file has no {split} rows")
    identities: list[SplitIdentity] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("split rows must be objects")
        identities.append(
            SplitIdentity(
                record_id=str(row.get("record_id", "")),
                content_sha256=str(row.get("content_sha256", "")),
            )
        )
    if len({item.record_id for item in identities}) != len(identities):
        raise ValueError("split contains duplicate record_id")
    if len({item.content_sha256 for item in identities}) != len(identities):
        raise ValueError("split contains duplicate content_sha256")
    return tuple(identities)


def run_formal_live_evaluation(
    *,
    split_path: Path = Path("evals/frozen_split_v1.json"),
    split: SplitName = "frozen_test",
    output_path: Path = Path("evals/predictions/deepseek-frozen-live.jsonl"),
    summary_path: Path = Path("evals/reports/deepseek-frozen-live-summary.json"),
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    experiment_id: str | None = None,
    max_provider_calls: int = 0,
    settings: AppSettings | None = None,
) -> FormalEvaluationSummary:
    """Run one exact LIVE pass with no result reuse and a complete denominator.

    The default path fails closed on any historical generation fingerprint.  An
    explicitly named dev-only experiment may instead force fresh provider calls;
    this is never permitted for the frozen split and is protected by a hard call cap.
    """

    if output_path.exists() or summary_path.exists():
        raise FileExistsError("formal evaluation outputs are append-only; choose new output paths")
    identities = load_split_identities(split_path, split=split)
    _validate_experiment_mode(split, experiment_id, max_provider_calls, len(identities))
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    profile, api_key = load_deepseek_local_profile(local_config)
    base_settings = LLMSettings(
        mode="live",
        base_url=profile["base_url"],
        chat_path=str(profile["chat_path"]),
        model=model,
        timeout_seconds=float(profile["timeout_seconds"]),
        max_output_tokens=8192,
        thinking="disabled",
    )
    contract = load_valid_contract_report(contract_report, expected_settings=base_settings)
    if not is_full_contract_report(contract):
        raise ValueError("full exact-model contract report is missing or mismatched")
    assert contract is not None
    if contract.get("prompt_version") != EXTRACT_PROMPT_VERSION:
        raise ValueError("full contract does not match the active extraction prompt")
    tested_at = datetime.fromisoformat(str(contract["tested_at"]))
    if tested_at.tzinfo is None:
        raise ValueError("contract tested_at must include a timezone")

    llm_settings = base_settings.model_copy(
        update={"exact_model_validated": True, "tested_at": str(contract["tested_at"])}
    )
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    raw_index = _index_raw_records(settings.storage.data_dir, identities)
    run_hash = _run_config_hash(
        identities,
        split,
        model,
        settings,
        rubric,
        experiment_id=experiment_id,
    )
    run_id = repository.start_run("live", run_hash)
    run_metadata = _run_metadata(
        run_id=run_id,
        model=model,
        tested_at=tested_at,
        settings=settings,
        rubric=rubric,
    )
    delegate = DeepSeekLLMAdapter(llm_settings)
    frozen_adapter = (
        FrozenNoCacheAuditedAdapter(
            delegate,
            repository=repository,
            data_dir=settings.storage.data_dir,
        )
        if experiment_id is None
        else None
    )
    call_budget = _ProviderCallBudget(max_provider_calls) if experiment_id else None
    predictions: list[PredictionRecord] = []
    telemetry: list[FormalRecordTelemetry] = []
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    try:
        for identity in identities:
            if experiment_id is None:
                assert frozen_adapter is not None
                adapter: FrozenNoCacheAuditedAdapter | ExperimentNoCacheAuditedAdapter
                adapter = frozen_adapter
            else:
                assert call_budget is not None
                logical_input_hash = hashlib.sha256(
                    (
                        f"{identity.record_id}|{identity.content_sha256}|{model}|"
                        f"{EXTRACT_PROMPT_VERSION}|{settings.schema_version}"
                    ).encode()
                ).hexdigest()
                adapter = ExperimentNoCacheAuditedAdapter(
                    delegate,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    experiment_id=experiment_id,
                    execution_id=run_id,
                    logical_input_hash=logical_input_hash,
                    can_start_call=call_budget.can_start,
                    on_response=call_budget.succeeded,
                    on_failure=call_budget.failed,
                )
            started = time.monotonic()
            mark = adapter.mark()
            outcome: Literal["succeeded", "failed", "abstained"]
            try:
                prediction, category, outcome = _process_identity(
                    identity,
                    raw_index=raw_index,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    adapter=adapter,
                    run=run_metadata,
                    rubric=rubric,
                )
                error_code = None
            except RecordProcessingError as exc:
                category = exc.predicted_category
                outcome = "failed"
                error_code = exc.error_code
                prediction = _failure_prediction(identity, run_metadata, category, error_code)
            except Exception as exc:
                category = AnnouncementCategory.AMBIGUOUS
                outcome = "failed"
                error_code = _safe_error_code(exc)
                prediction = _failure_prediction(identity, run_metadata, category, error_code)
            events = adapter.telemetry_since(mark)
            repair_count = min(1, sum(item.stage == "repair" for item in events))
            if prediction.repair_count != repair_count:
                prediction = prediction.model_copy(update={"repair_count": repair_count})
            predictions.append(prediction)
            telemetry.append(
                _record_telemetry(
                    identity.record_id,
                    category,
                    outcome,
                    error_code,
                    events,
                    _elapsed_ms(started),
                )
            )
        _write_predictions(output_path, predictions)
        summary = _build_summary(split, run_metadata, output_path, telemetry)
        _write_json(summary_path, summary.model_dump(mode="json"))
        repository.finish_run(run_id)
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        delegate.close()
        if previous_key is None:
            os.environ.pop(llm_settings.api_key_env, None)
        else:
            os.environ[llm_settings.api_key_env] = previous_key
        engine.dispose()
    return summary


def _process_identity(
    identity: SplitIdentity,
    *,
    raw_index: Mapping[str, _RawRecord],
    repository: Repository,
    data_dir: Path,
    adapter: FrozenNoCacheAuditedAdapter | ExperimentNoCacheAuditedAdapter,
    run: RunMetadata,
    rubric: RubricConfig,
    schema_version: str | None = None,
    prompt_version: str | None = None,
    apply_rubric_proposal: bool = False,
) -> tuple[PredictionRecord, AnnouncementCategory, Literal["succeeded", "abstained"]]:
    category = AnnouncementCategory.AMBIGUOUS
    mark = adapter.mark()
    try:
        source = _recover_source(identity, raw_index, repository, data_dir)
        document = parse_pdf(data_dir / source.relative_path)
        if document.content_sha256 != identity.content_sha256:
            raise ValueError("immutable PDF content hash mismatch")
        category = classify_announcement(source.title, document.full_text)
        title = _locatable_title(document, source.title, category)
        if category not in {
            AnnouncementCategory.EARNINGS_FORECAST,
            AnnouncementCategory.MAJOR_CONTRACT,
            AnnouncementCategory.DIVIDEND_DISTRIBUTION,
            AnnouncementCategory.OWNERSHIP_CHANGE,
        }:
            analysis = _build_abstention_analysis(document, source, title, category, run)
            return (
                PredictionRecord(
                    record_id=identity.record_id,
                    content_sha256=identity.content_sha256,
                    run=run,
                    repair_count=0,
                    analysis=analysis.model_dump(mode="json"),
                    schema_error=None,
                    score_artifact=None,
                ),
                category,
                "abstained",
            )

        sign_date, sign_date_raw = parse_sign_date(document)
        analysis, _fingerprint = extract_with_adapter(
            document=document,
            title=title,
            category=category,
            source_metadata={
                "source": "cninfo",
                "source_announcement_id": identity.record_id,
                "source_url": source.source_url,
                "pdf_url": source.pdf_url,
                "issuer_name": source.issuer_name,
                "issuer_code": source.issuer_code,
                "sign_date": sign_date.isoformat() if sign_date else None,
                "sign_date_raw": sign_date_raw,
                "publish_at": source.publish_at.astimezone(UTC).isoformat(),
                "raw_response_sha256": source.raw_response_sha256,
                "publish_at_source_record_path": source.publish_at_source_record_path,
                "announcement_version_id": source.version_id,
                "source_query_category": None,
                "model_tested_at": run.tested_at.isoformat(),
            },
            adapter=adapter,
            model=run.model_id,
            schema_version=schema_version or run.schema_version,
            prompt_version=prompt_version or run.prompt_version,
        )
        if analysis.extraction_metadata.model_id != run.model_id:
            raise ValueError("provider returned a different exact model")
        usable_pages = sum(page.quality.usable for page in document.pages)
        rubric_validation = None
        rubric_request_mark = adapter.mark()
        if apply_rubric_proposal:
            from app.pipeline.rubric_proposal import propose_rubric

            rubric_validation, _rubric_request = propose_rubric(
                analysis,
                rubric,
                adapter=adapter,
                model=run.model_id,
            )
        score = score_analysis(
            analysis,
            rubric,
            text_quality=Decimal(usable_pages) / Decimal(document.page_count),
            page_coverage=Decimal(len(document.coverage_pages)) / Decimal(document.page_count),
            rubric_proposal=rubric_validation,
        )
        analysis = align_analysis_validation(analysis, score)
        analysis_output_adapter.validate_python(analysis.model_dump(mode="json"))
        repository.persist_analysis_and_score(
            run_id=run.run_id,
            version_id=source.version_id,
            analysis=analysis,
            score=score,
            source_kind="formal_eval_model",
        )
        repository.link_model_generations(
            adapter.fingerprints_since(mark),
            analysis.analysis_id,
        )
        if (
            rubric_validation is not None
            and isinstance(adapter, ExperimentNoCacheAuditedAdapter)
        ):
            proposal_call_ids = adapter.provider_call_ids_since(rubric_request_mark)
            if len(proposal_call_ids) != 1:
                raise ValueError("rubric proposal must map to exactly one provider call")
            repository.record_rubric_proposal(
                extraction_id=analysis.analysis_id,
                provider_call_id=proposal_call_ids[0],
                validation=rubric_validation,
                rubric_version=rubric.version,
            )
        repair_count = min(
            1,
            sum(item.stage == "repair" for item in adapter.telemetry_since(mark)),
        )
        return (
            PredictionRecord(
                record_id=identity.record_id,
                content_sha256=identity.content_sha256,
                run=run,
                repair_count=repair_count,
                analysis=analysis.model_dump(mode="json"),
                schema_error=None,
                score_artifact=score.model_dump(mode="json"),
            ),
            category,
            "succeeded",
        )
    except Exception as exc:
        raise RecordProcessingError(_safe_error_code(exc), category) from None


def _recover_source(
    identity: SplitIdentity,
    raw_index: Mapping[str, _RawRecord],
    repository: Repository,
    data_dir: Path,
) -> RecoveredSource:
    raw = raw_index.get(identity.record_id)
    if raw is None:
        raise ValueError("append-only CNINFO source record is missing")
    with repository.engine.connect() as connection:
        row = connection.execute(
            select(
                AnnouncementVersion.id.label("version_id"),
                AnnouncementVersion.content_sha256,
                AnnouncementVersion.source_url,
                AnnouncementVersion.pdf_url,
                Artifact.relative_path,
            )
            .select_from(Announcement)
            .join(
                AnnouncementVersion,
                AnnouncementVersion.id == Announcement.latest_version_id,
            )
            .join(Artifact, Artifact.id == AnnouncementVersion.pdf_artifact_id)
            .where(
                Announcement.source == "cninfo",
                Announcement.source_announcement_id == identity.record_id,
            )
            .limit(1)
        ).mappings().first()
    if row is None:
        raise ValueError("SQLite source registration is missing")
    if str(row["content_sha256"]) != identity.content_sha256:
        raise ValueError("split hash does not match latest immutable version")
    relative_path = str(row["relative_path"])
    if not (data_dir / relative_path).is_file():
        raise ValueError("registered immutable PDF artifact is missing")
    return RecoveredSource(
        record_id=identity.record_id,
        content_sha256=identity.content_sha256,
        version_id=str(row["version_id"]),
        relative_path=relative_path,
        source_url=str(row["source_url"]),
        pdf_url=str(row["pdf_url"]),
        title=raw.title,
        issuer_code=raw.issuer_code,
        issuer_name=raw.issuer_name,
        publish_at=raw.publish_at,
        raw_response_sha256=raw.raw_response_sha256,
        publish_at_source_record_path=raw.publish_at_source_record_path,
    )


def _index_raw_records(
    data_dir: Path,
    identities: tuple[SplitIdentity, ...],
) -> dict[str, _RawRecord]:
    wanted = {item.record_id for item in identities}
    found: dict[str, _RawRecord] = {}
    for path in sorted((data_dir / "raw" / "source" / "cninfo").rglob("*.json")):
        try:
            encoded = path.read_bytes()
            body: object = json.loads(encoded)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(body, dict):
            continue
        rows = body.get("announcements")
        if not isinstance(rows, list):
            continue
        raw_hash = hashlib.sha256(encoded).hexdigest()
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            record_id = str(row.get("announcementId", ""))
            if record_id not in wanted or record_id in found:
                continue
            title = _clean_source_text(row.get("announcementTitle"))
            issuer_code = _clean_source_text(row.get("secCode"))
            issuer_name = _clean_source_text(row.get("secName"))
            published = _source_datetime(row.get("announcementTime"))
            if not all((title, issuer_code, issuer_name)) or published is None:
                continue
            found[record_id] = _RawRecord(
                title,
                issuer_code,
                issuer_name,
                published,
                raw_hash,
                f"/announcements/{index}/announcementTime",
            )
        if set(found) == wanted:
            break
    return found


def _clean_source_text(value: object) -> str:
    if value is None:
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", str(value))).strip()


def _source_datetime(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000, tz=UTC)
    if isinstance(value, str):
        try:
            if value.isdigit():
                return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def _locatable_title(
    document: ParsedDocument,
    source_title: str,
    category: AnnouncementCategory,
) -> str:
    if locate_evidence(document, source_title) is not None:
        return source_title
    keyword_map = {
        AnnouncementCategory.EARNINGS_FORECAST: ("业绩预告", "业绩预盈", "业绩预增"),
        AnnouncementCategory.MAJOR_CONTRACT: ("重大合同", "中标", "签订合同", "合同"),
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: ("权益分派", "利润分配", "分红"),
        AnnouncementCategory.OWNERSHIP_CHANGE: ("权益变动", "减持", "增持", "股份"),
        AnnouncementCategory.AMBIGUOUS: ("公告",),
        AnnouncementCategory.OTHER: ("公告",),
    }
    candidates = [
        line.strip()
        for line in document.pages[0].normalized_text.splitlines()[:40]
        if line.strip() and any(word in line for word in keyword_map[category])
    ]
    if not candidates:
        raise ValueError("no locatable PDF title/category anchor")
    return max(candidates, key=len)


def _build_abstention_analysis(
    document: ParsedDocument,
    source: RecoveredSource,
    title: str,
    category: AnnouncementCategory,
    run: RunMetadata,
) -> Any:
    issuer_name = _pdf_fact(document, "/announcement/issuer_name", source.issuer_name)
    issuer_code = _pdf_fact(document, "/announcement/issuer_code", source.issuer_code)
    title_fact = _pdf_fact(document, "/announcement/title", title)
    sign_date, sign_raw = parse_sign_date(document)
    sign_fact: Fact[Any]
    if sign_date is None or sign_raw is None:
        sign_fact = Fact(
            value_raw=None,
            value_normalized=None,
            unit=None,
            evidence=(),
            missing_reason=MissingReason.PARSER_MISSING,
            normalization_notes=("no exact PDF sign date was parsed",),
        )
    else:
        sign_fact = _pdf_fact(
            document,
            "/announcement/sign_date",
            sign_raw,
            normalized=sign_date,
        )
    location = locate_evidence(document, title)
    if location is None:
        raise ValueError("classification title evidence is not locatable")
    page, source_hash, bbox = location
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
    common = CommonAnnouncement(
        source="cninfo",
        source_announcement_id=source.record_id,
        source_url=source.source_url,
        pdf_url=source.pdf_url,
        issuer_name=issuer_name,
        issuer_code=issuer_code,
        title=title_fact,
        publish_at=SourceValue(
            value_raw=source.publish_at.astimezone(UTC).isoformat(),
            value_normalized=source.publish_at.astimezone(UTC),
            source_record_path=source.publish_at_source_record_path,
            raw_response_sha256=source.raw_response_sha256,
        ),
        sign_date=sign_fact,
        announcement_number=None,
        source_query_category=None,
        content_sha256=document.content_sha256,
        revision_group_id=None,
        revision_relation=RevisionRelation.NONE,
        supersedes_version_id=None,
        conflict_flags=(),
    )
    metadata = ExtractionMetadata(
        provider=run.provider,
        model_id=run.model_id,
        tested_at=run.tested_at,
        temperature=Decimal(0),
        top_p=Decimal(1),
        system_prompt_hash=run.system_prompt_hash,
        user_prompt_hash=hashlib.sha256(
            f"classification_abstention|{document.content_sha256}|{category.value}".encode()
        ).hexdigest(),
        prompt_version=run.prompt_version,
        input_text_hash=hashlib.sha256(document.full_text.encode()).hexdigest(),
        coverage_pages=document.coverage_pages,
        total_pages=document.page_count,
        omitted_ranges=document.omitted_ranges,
        coverage_reason=document.coverage_reason,
        raw_model_artifact_ref=None,
        input_tokens=None,
        output_tokens=None,
        latency_ms=0,
        call_status="not_called_classification_abstention",
        parser_version="parser_config_v1",
        classifier_version="title_body_rules_v1",
        run_mode="live",
    )
    return analysis_output_adapter.validate_python(
        {
            "analysis_id": hashlib.sha256(
                f"formal-abstention|{run.run_id}|{source.record_id}".encode()
            ).hexdigest()[:36],
            "announcement_version_id": source.version_id,
            "announcement": common.model_dump(mode="json"),
            "predicted_category": category.value,
            "category_evidence": [category_evidence.model_dump(mode="json")],
            "payload": None,
            "summary_claims": [],
            "validation": ValidationResult(
                schema_valid=True,
                business_rules_valid=True,
                evidence_valid=True,
                score_coverage=Decimal(0),
                quality_score=Decimal(0),
                score_status=ScoreStatus.INSUFFICIENT_DATA,
                error_codes=("CLASSIFIER_ABSTAINED",),
                manual_review_reasons=("classifier returned other or ambiguous",),
            ).model_dump(mode="json"),
            "extraction_metadata": metadata.model_dump(mode="json"),
        }
    )


def _pdf_fact(
    document: ParsedDocument,
    path: str,
    raw: str,
    *,
    normalized: Any | None = None,
) -> Fact[Any]:
    location = locate_evidence(document, raw)
    if location is None:
        raise ValueError("common PDF fact is not locatable")
    page, source_hash, bbox = location
    evidence = Evidence(
        evidence_id=hashlib.sha256(f"{path}|{raw}".encode()).hexdigest()[:24],
        field_path=path,
        page=page,
        evidence_text=raw,
        bbox=bbox,
        text_extraction_method=ExtractionMethod.NATIVE_TEXT,
        source_text_hash=source_hash,
        locatable=True,
    )
    return Fact(
        value_raw=raw,
        value_normalized=raw if normalized is None else normalized,
        unit=None,
        evidence=(evidence,),
        missing_reason=None,
        normalization_notes=(),
    )


def _run_metadata(
    *,
    run_id: str,
    model: str,
    tested_at: datetime,
    settings: AppSettings,
    rubric: RubricConfig,
) -> RunMetadata:
    system_request = LLMRequest(
        stage="extract",
        document_text="",
        prompt_version=EXTRACT_PROMPT_VERSION,
        schema_version=settings.schema_version,
        model=model,
        generation_config={"temperature": 0, "top_p": 1},
        target_category=AnnouncementCategory.EARNINGS_FORECAST.value,
    )
    system_hash = hashlib.sha256(build_messages(system_request)[0]["content"].encode()).hexdigest()
    schema_path = PROJECT_ROOT / "schemas" / "extraction-schema.md"
    return RunMetadata(
        run_id=run_id,
        provider="deepseek",
        model_id=model,
        tested_at=tested_at,
        run_mode="live",
        prompt_version=EXTRACT_PROMPT_VERSION,
        system_prompt_hash=system_hash,
        schema_version=settings.schema_version,
        schema_hash=hashlib.sha256(schema_path.read_bytes()).hexdigest(),
        rubric_version=rubric.version,
        rubric_hash=hashlib.sha256(settings.rubric_path.read_bytes()).hexdigest(),
        dataset_version=DATASET_VERSION,
    )


def _run_config_hash(
    identities: tuple[SplitIdentity, ...],
    split: SplitName,
    model: str,
    settings: AppSettings,
    rubric: RubricConfig,
    *,
    experiment_id: str | None = None,
) -> str:
    value = {
        "runner": FORMAL_RUNNER_VERSION,
        "split": split,
        "identities": [item.model_dump(mode="json") for item in identities],
        "model": model,
        "prompt_version": EXTRACT_PROMPT_VERSION,
        "schema_version": settings.schema_version,
        "rubric_version": rubric.version,
        "rubric_hash": hashlib.sha256(settings.rubric_path.read_bytes()).hexdigest(),
        "experiment_id": experiment_id,
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _failure_prediction(
    identity: SplitIdentity,
    run: RunMetadata,
    category: AnnouncementCategory,
    error_code: str,
) -> PredictionRecord:
    return PredictionRecord(
        record_id=identity.record_id,
        content_sha256=identity.content_sha256,
        run=run,
        repair_count=0,
        analysis={"predicted_category": category.value},
        schema_error=error_code,
        score_artifact=None,
    )


def _record_telemetry(
    record_id: str,
    category: AnnouncementCategory,
    status: Literal["succeeded", "failed", "abstained"],
    error_code: str | None,
    events: tuple[CallTelemetry, ...],
    total_latency_ms: int,
) -> FormalRecordTelemetry:
    return FormalRecordTelemetry(
        record_id=record_id,
        predicted_category=category.value,
        status=status,
        error_code=error_code,
        provider_calls=sum(item.provider_called for item in events),
        repair_count=min(1, sum(item.stage == "repair" for item in events)),
        input_tokens=sum(item.input_tokens or 0 for item in events),
        output_tokens=sum(item.output_tokens or 0 for item in events),
        provider_latency_ms=sum(item.latency_ms for item in events),
        total_latency_ms=total_latency_ms,
    )


def _build_summary(
    split: SplitName,
    run: RunMetadata,
    output_path: Path,
    records: list[FormalRecordTelemetry],
) -> FormalEvaluationSummary:
    return FormalEvaluationSummary(
        split=split,
        run=run,
        record_count=len(records),
        succeeded=sum(item.status == "succeeded" for item in records),
        failed=sum(item.status == "failed" for item in records),
        abstained=sum(item.status == "abstained" for item in records),
        provider_calls=sum(item.provider_calls for item in records),
        repair_count=sum(item.repair_count for item in records),
        input_tokens=sum(item.input_tokens for item in records),
        output_tokens=sum(item.output_tokens for item in records),
        provider_latency_ms=sum(item.provider_latency_ms for item in records),
        records=tuple(records),
        prediction_path=str(output_path),
    )


def _write_predictions(path: Path, predictions: list[PredictionRecord]) -> None:
    if path.exists():
        raise FileExistsError("prediction artifact already exists")
    encoded = "\n".join(item.model_dump_json() for item in predictions) + "\n"
    _atomic_write(path, encoded)


def _write_json(path: Path, value: object) -> None:
    if path.exists():
        raise FileExistsError("summary artifact already exists")
    _atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2))


def _atomic_write(path: Path, encoded: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}.partial")
    try:
        with partial.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def _safe_error_code(exc: Exception) -> str:
    if isinstance(exc, HistoricalGenerationForbidden):
        return "HISTORICAL_GENERATION_FORBIDDEN"
    if isinstance(exc, DeepSeekAuthenticationError):
        return "LLM_AUTHENTICATION_FAILED"
    if isinstance(exc, DeepSeekTransportError):
        return "LLM_TRANSPORT_FAILED"
    if isinstance(exc, DeepSeekContractError):
        return "LLM_CONTRACT_FAILED"
    if isinstance(exc, DeepSeekRequestError):
        return "LLM_REQUEST_FAILED"
    if isinstance(exc, DeepSeekError):
        return "LLM_FAILED"
    if isinstance(exc, ExtractionFailure):
        return exc.error_codes[0] if exc.error_codes else "EXTRACTION_FAILED"
    if isinstance(exc, (OSError, ValueError, KeyError, TypeError)):
        return "LOCAL_INPUT_OR_VALIDATION_FAILED"
    return "UNEXPECTED_ERROR"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


__all__ = [
    "CallTelemetry",
    "FormalEvaluationSummary",
    "FormalRecordTelemetry",
    "FrozenNoCacheAuditedAdapter",
    "HistoricalGenerationForbidden",
    "SplitIdentity",
    "load_split_identities",
    "run_formal_live_evaluation",
]
