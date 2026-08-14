"""Cache-free LIVE A/B and stability execution with append-only audit artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from sqlalchemy import func, or_, select
from sqlalchemy.engine import Engine

from app.adapters.llm.base import LLMRequest, LLMResponse
from app.adapters.llm.deepseek import DeepSeekLLMAdapter
from app.adapters.llm.prompts import build_messages
from app.config import PROJECT_ROOT, AppSettings, LLMSettings
from app.domain.enums import AnnouncementCategory
from app.experiments import (
    ABMetrics,
    ABObservation,
    ABPlan,
    ABReport,
    BudgetStopReason,
    ExperimentBudget,
    ExperimentUsage,
    StabilityObservation,
    StabilityPlan,
    StabilityReport,
)
from app.formal_evaluation import (
    DATASET_VERSION,
    ExperimentNoCacheAuditedAdapter,
    RecordProcessingError,
    SplitIdentity,
    _failure_prediction,
    _index_raw_records,
    _process_identity,
    _RawRecord,
    _safe_error_code,
    _write_json,
    _write_predictions,
    load_split_identities,
)
from app.live_llm import load_deepseek_local_profile, load_valid_contract_report
from app.pipeline.extract import (
    CANDIDATE_EXTRACT_PROMPT_VERSION,
    EXTRACT_PROMPT_VERSION,
    MAJOR_CONTRACT_V8_PROMPT_VERSION,
)
from app.quality_evaluation import (
    GoldRecord,
    PredictionRecord,
    QualityEvaluationReport,
    RunMetadata,
    evaluate_quality,
    load_gold_jsonl_files,
    load_prediction_jsonl,
)
from app.rubric import RubricConfig, load_rubric
from app.storage.db import build_engine, upgrade_database
from app.storage.models import ProviderCall
from app.storage.repository import Repository

_GOLD_PATHS = (
    Path("evals/ai_prelabel/earnings_forecast.jsonl"),
    Path("evals/ai_prelabel/major_contract.jsonl"),
    Path("evals/ai_prelabel/dividend_distribution.jsonl"),
    Path("evals/ai_prelabel/ownership_change.jsonl"),
)
_SHARED_EXPERIMENT_PREFIXES = ("dev-ab-v7", "candidate-challenge-v7", "stability-v7")


class _BudgetLedger:
    def __init__(
        self,
        budget: ExperimentBudget,
        initial_usage: ExperimentUsage | None = None,
    ) -> None:
        self.budget = budget
        self.usage = initial_usage or ExperimentUsage()

    def can_start(self) -> bool:
        return self.usage.can_start_call(self.budget)

    def succeeded(self, response: LLMResponse) -> None:
        self.usage = self.usage.consume(
            self.budget,
            calls=1,
            input_tokens=response.input_tokens or 0,
            output_tokens=response.output_tokens or 0,
        )

    def failed(self) -> None:
        self.usage = self.usage.consume(self.budget, calls=1)


def _shared_experiment_usage(repository: Repository) -> ExperimentUsage:
    """Recover the append-only budget ledger shared by A/B, challenge and stability."""

    predicates = tuple(
        ProviderCall.experiment_id.like(f"{prefix}%")
        for prefix in _SHARED_EXPERIMENT_PREFIXES
    )
    with repository.engine.connect() as connection:
        row = connection.execute(
            select(
                func.count(ProviderCall.id),
                func.coalesce(func.sum(ProviderCall.input_tokens), 0),
                func.coalesce(func.sum(ProviderCall.output_tokens), 0),
            ).where(or_(*predicates))
        ).one()
    calls, input_tokens, output_tokens = (int(value) for value in row)
    budget = ExperimentBudget()
    reasons = []
    if calls >= budget.max_calls:
        reasons.append(BudgetStopReason.CALL_LIMIT)
    if input_tokens >= budget.max_input_tokens:
        reasons.append(BudgetStopReason.INPUT_TOKEN_LIMIT)
    if output_tokens >= budget.max_output_tokens:
        reasons.append(BudgetStopReason.OUTPUT_TOKEN_LIMIT)
    return ExperimentUsage(
        calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        stopped=bool(reasons),
        stop_reasons=tuple(reasons),
    )


def _load_live_context(
    *,
    settings: AppSettings,
    local_config: Path,
    contract_report: Path,
    model: str,
) -> tuple[dict[str, object], str, LLMSettings, datetime]:
    profile, api_key = load_deepseek_local_profile(local_config)
    llm_settings = LLMSettings(
        mode="live",
        base_url=profile["base_url"],
        chat_path=str(profile["chat_path"]),
        model=model,
        timeout_seconds=float(profile["timeout_seconds"]),
        max_output_tokens=8192,
        thinking="disabled",
    )
    contract = load_valid_contract_report(contract_report, expected_settings=llm_settings)
    if contract is None:
        raise ValueError("parent exact-model contract report is missing or mismatched")
    tested_at = datetime.fromisoformat(str(contract["tested_at"]))
    if tested_at.tzinfo is None:
        raise ValueError("contract tested_at must include a timezone")
    llm_settings = llm_settings.model_copy(
        update={"exact_model_validated": True, "tested_at": str(contract["tested_at"])}
    )
    return contract, api_key, llm_settings, tested_at


def _run_metadata(
    *,
    run_id: str,
    model: str,
    tested_at: datetime,
    prompt_version: str,
    schema_version: str,
    rubric: RubricConfig,
    settings: AppSettings,
) -> RunMetadata:
    system_request = LLMRequest(
        stage="extract",
        document_text="",
        prompt_version=prompt_version,
        schema_version=schema_version,
        model=model,
        generation_config={"temperature": 0, "top_p": 1},
        target_category=AnnouncementCategory.MAJOR_CONTRACT.value,
    )
    schema_path = PROJECT_ROOT / "schemas" / "extraction-schema.md"
    return RunMetadata(
        run_id=run_id,
        provider="deepseek",
        model_id=model,
        tested_at=tested_at,
        run_mode="live",
        prompt_version=prompt_version,
        system_prompt_hash=hashlib.sha256(
            build_messages(system_request)[0]["content"].encode()
        ).hexdigest(),
        schema_version=schema_version,
        schema_hash=hashlib.sha256(schema_path.read_bytes()).hexdigest(),
        rubric_version=rubric.version,
        rubric_hash=hashlib.sha256(settings.rubric_path.read_bytes()).hexdigest(),
        dataset_version=DATASET_VERSION,
    )


def _gold() -> tuple[GoldRecord, ...]:
    return load_gold_jsonl_files(
        _GOLD_PATHS,
        rubric_sidecar=Path("evals/ai_prelabel/earnings_rubric_v1.json"),
    )


def _metrics(report: QualityEvaluationReport) -> ABMetrics:
    unsupported = report.unsupported_fact_rate.rate
    numeric = report.numeric_accuracy.rate
    evidence = report.evidence_support.rate
    return ABMetrics(
        schema_valid=report.schema_valid.rate == 1.0,
        classification_correct=report.classification_macro_f1 == 1.0,
        key_field_precision=report.key_fields.micro.precision,
        key_field_recall=report.key_fields.micro.recall,
        key_field_f1=report.key_fields.micro.f1,
        numeric_accuracy=numeric or 0.0,
        evidence_support_rate=evidence or 0.0,
        unsupported_fact_claim_rate=unsupported or 0.0,
    )


def _single_record_metrics(
    gold: tuple[GoldRecord, ...], prediction: PredictionRecord
) -> ABMetrics:
    matching_gold = tuple(item for item in gold if item.record_id == prediction.record_id)
    if len(matching_gold) != 1:
        raise ValueError("single-record diagnostics require exactly one matching reference row")
    report = evaluate_quality(
        matching_gold,
        (prediction,),
        split="dev",
        require_formal_shape=False,
        require_live=True,
    )
    metrics = _metrics(report)
    analysis = prediction.analysis if isinstance(prediction.analysis, dict) else {}
    predicted_category = analysis.get("predicted_category")
    return metrics.model_copy(
        update={"classification_correct": predicted_category == matching_gold[0].gold_category}
    )


def _logical_hash(identity: SplitIdentity, model: str) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "record_id": identity.record_id,
                "content_sha256": identity.content_sha256,
                "model": model,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def rescore_dev_prompt_ab(
    *,
    input_dir: Path,
    output_path: Path,
    split_path: Path = Path("evals/frozen_split_v1.json"),
) -> dict[str, object]:
    """Recompute per-record A/B deltas without any provider or network call.

    Early experiment reports accidentally copied aggregate arm metrics into each
    observation. This append-only rescore keeps the original call audit intact
    while binding each pair to its own gold/prediction row.
    """

    if output_path.exists():
        raise FileExistsError("rescored A/B report is append-only")
    source_report_path = input_dir / "report.json"
    source_observations_path = input_dir / "observations.json"
    source_report: object = json.loads(source_report_path.read_text(encoding="utf-8"))
    source_observations: object = json.loads(
        source_observations_path.read_text(encoding="utf-8")
    )
    if not isinstance(source_report, dict) or not isinstance(source_observations, list):
        raise ValueError("A/B source report has an invalid shape")
    identities = load_split_identities(split_path, split="dev")
    frozen = load_split_identities(split_path, split="frozen_test")
    experiment_id = str(source_report.get("experiment_id") or "")
    plan = ABPlan(
        experiment_id=experiment_id,
        dev_record_ids=tuple(item.record_id for item in identities),
        frozen_record_ids=tuple(item.record_id for item in frozen),
    )
    gold = _gold()
    predictions = {
        variant: load_prediction_jsonl(input_dir / f"predictions-{variant}.jsonl")
        for variant in ("A", "B")
    }
    prediction_by_key = {
        (variant, prediction.record_id): prediction
        for variant, rows in predictions.items()
        for prediction in rows
    }
    corrected: list[ABObservation] = []
    for raw_observation in source_observations:
        observation = ABObservation.model_validate(raw_observation)
        prediction = prediction_by_key.get((observation.variant, observation.record_id))
        if prediction is None:
            raise ValueError("A/B observation has no matching prediction")
        corrected.append(
            observation.model_copy(update={"metrics": _single_record_metrics(gold, prediction)})
        )
    report = ABReport.from_observations(plan, corrected)
    arm_quality = {
        variant: evaluate_quality(
            gold,
            rows,
            split="dev",
            require_formal_shape=False,
            require_live=True,
        )
        for variant, rows in predictions.items()
    }
    result: dict[str, object] = {
        **report.model_dump(mode="json"),
        "rescore_only": True,
        "provider_calls_added": 0,
        "source_report": str(source_report_path),
        "source_report_sha256": hashlib.sha256(source_report_path.read_bytes()).hexdigest(),
        "correction": "per-record metrics replace aggregate arm metrics copied into observations",
        "source_usage": source_report.get("usage"),
        "arm_quality": {
            variant: quality.model_dump(mode="json")
            for variant, quality in arm_quality.items()
        },
        "observations": [item.model_dump(mode="json") for item in corrected],
    }
    _write_json(output_path, result)
    return result


def run_dev_prompt_ab(
    *,
    split_path: Path = Path("evals/frozen_split_v1.json"),
    output_dir: Path = Path("evals/experiments/dev-ab-v7"),
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    experiment_id: str = "dev-ab-v7",
    settings: AppSettings | None = None,
) -> ABReport:
    """Execute interleaved A=v6/v1 and B=v7/v2 on dev only."""

    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.json"
    if report_path.exists():
        raise FileExistsError("A/B output is append-only; choose another output directory")
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    identities = load_split_identities(split_path, split="dev")
    frozen = load_split_identities(split_path, split="frozen_test")
    plan = ABPlan(
        experiment_id=experiment_id,
        dev_record_ids=tuple(item.record_id for item in identities),
        frozen_record_ids=tuple(item.record_id for item in frozen),
    )
    identity_by_id = {item.record_id: item for item in identities}
    contract, api_key, llm_settings, tested_at = _load_live_context(
        settings=settings,
        local_config=local_config,
        contract_report=contract_report,
        model=model,
    )
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    raw_index = _index_raw_records(settings.storage.data_dir, identities)
    ledger = _BudgetLedger(plan.budget, _shared_experiment_usage(repository))
    if not ledger.can_start():
        engine.dispose()
        raise RuntimeError("EXPERIMENT_SHARED_BUDGET_STOPPED")
    return _execute_dev_prompt_ab(
        output_dir=output_dir,
        report_path=report_path,
        contract_report=contract_report,
        model=model,
        experiment_id=experiment_id,
        settings=settings,
        plan=plan,
        identity_by_id=identity_by_id,
        contract=contract,
        api_key=api_key,
        llm_settings=llm_settings,
        tested_at=tested_at,
        engine=engine,
        repository=repository,
        rubric=rubric,
        raw_index=raw_index,
        ledger=ledger,
    )


def run_major_contract_prompt_v8_ab(
    *,
    split_path: Path = Path("evals/frozen_split_v1.json"),
    output_dir: Path = Path("evals/experiments/major-contract-v8-ab"),
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    experiment_id: str = "major-contract-v8-ab",
    settings: AppSettings | None = None,
) -> dict[str, object]:
    """Run a cache-free, paired v7/v2 versus v8/v2 test on five contract dev rows."""

    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.json"
    if report_path.exists():
        raise FileExistsError("v8 A/B output is append-only; choose another output directory")
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    all_dev = load_split_identities(split_path, split="dev")
    frozen_ids = {item.record_id for item in load_split_identities(split_path, split="frozen_test")}
    gold = _gold()
    contract_gold = tuple(
        item
        for item in gold
        if item.split == "dev" and item.gold_category == AnnouncementCategory.MAJOR_CONTRACT
    )
    contract_ids = {item.record_id for item in contract_gold}
    identities = tuple(item for item in all_dev if item.record_id in contract_ids)
    if len(identities) != 5 or len(contract_gold) != 5:
        raise ValueError("v8 A/B requires exactly five major-contract dev records")
    if contract_ids & frozen_ids:
        raise ValueError("frozen-test records are forbidden in v8 A/B")
    contract, api_key, llm_settings, tested_at = _load_live_context(
        settings=settings,
        local_config=local_config,
        contract_report=contract_report,
        model=model,
    )
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    raw_index = _index_raw_records(settings.storage.data_dir, identities)
    ledger = _BudgetLedger(ExperimentBudget())
    hard_call_cap = 30
    variants = {
        "A": (CANDIDATE_EXTRACT_PROMPT_VERSION, "extraction.v2"),
        "B": (MAJOR_CONTRACT_V8_PROMPT_VERSION, "extraction.v2"),
    }
    run_ids = {
        variant: repository.start_run(
            "live", hashlib.sha256(f"{experiment_id}|{variant}".encode()).hexdigest()
        )
        for variant in variants
    }
    runs = {
        variant: _run_metadata(
            run_id=run_ids[variant],
            model=model,
            tested_at=tested_at,
            prompt_version=prompt_version,
            schema_version=schema_version,
            rubric=rubric,
            settings=settings,
        )
        for variant, (prompt_version, schema_version) in variants.items()
    }
    delegate = DeepSeekLLMAdapter(llm_settings)
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    predictions: dict[str, list[PredictionRecord]] = {"A": [], "B": []}
    observations: list[dict[str, object]] = []
    try:
        sequence = 0
        for index, identity in enumerate(identities):
            order = ("A", "B") if index % 2 == 0 else ("B", "A")
            for variant in order:
                sequence += 1
                prompt_version, schema_version = variants[variant]
                logical_hash = _logical_hash(identity, model)

                def can_start_call() -> bool:
                    return ledger.usage.calls < hard_call_cap and ledger.can_start()

                adapter = ExperimentNoCacheAuditedAdapter(
                    delegate,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    experiment_id=experiment_id,
                    execution_id=run_ids[variant],
                    logical_input_hash=logical_hash,
                    can_start_call=can_start_call,
                    on_response=ledger.succeeded,
                    on_failure=ledger.failed,
                )
                mark = adapter.mark()
                started = time.monotonic()
                try:
                    prediction, _category, _outcome = _process_identity(
                        identity,
                        raw_index=raw_index,
                        repository=repository,
                        data_dir=settings.storage.data_dir,
                        adapter=adapter,
                        run=runs[variant],
                        rubric=rubric,
                        schema_version=schema_version,
                        prompt_version=prompt_version,
                        apply_rubric_proposal=False,
                    )
                except RecordProcessingError as exc:
                    prediction = _failure_prediction(
                        identity, runs[variant], exc.predicted_category, exc.error_code
                    )
                except Exception as exc:
                    prediction = _failure_prediction(
                        identity,
                        runs[variant],
                        AnnouncementCategory.AMBIGUOUS,
                        _safe_error_code(exc),
                    )
                events = adapter.telemetry_since(mark)
                repair_count = min(1, sum(item.stage == "repair" for item in events))
                if prediction.repair_count != repair_count:
                    prediction = prediction.model_copy(update={"repair_count": repair_count})
                predictions[variant].append(prediction)
                metrics = _single_record_metrics(contract_gold, prediction)
                observations.append(
                    {
                        "sequence": sequence,
                        "record_id": identity.record_id,
                        "variant": variant,
                        "prompt_version": prompt_version,
                        "schema_version": schema_version,
                        "logical_input_hash": logical_hash,
                        "provider_call_ids": list(adapter.provider_call_ids_since(mark)),
                        "provider_call_count": len(adapter.provider_call_ids_since(mark)),
                        "repair_count": repair_count,
                        "input_tokens": sum(item.input_tokens or 0 for item in events),
                        "output_tokens": sum(item.output_tokens or 0 for item in events),
                        "latency_ms": max(
                            int((time.monotonic() - started) * 1000),
                            sum(item.latency_ms for item in events),
                        ),
                        "metrics": metrics.model_dump(mode="json"),
                    }
                )
        arm_quality = {
            variant: evaluate_quality(
                contract_gold,
                rows,
                split="dev",
                require_formal_shape=False,
                require_live=True,
            )
            for variant, rows in predictions.items()
        }
        for variant, rows in predictions.items():
            _write_predictions(output_dir / f"predictions-{variant}.jsonl", rows)
            repository.finish_run(run_ids[variant])
        by_key = {
            (str(item["record_id"]), str(item["variant"])): item for item in observations
        }
        metric_names = tuple(ABMetrics.model_fields)
        paired_deltas: list[dict[str, object]] = []
        for identity in identities:
            baseline = cast(dict[str, object], by_key[(identity.record_id, "A")]["metrics"])
            candidate = cast(dict[str, object], by_key[(identity.record_id, "B")]["metrics"])
            paired_deltas.append(
                {
                    "record_id": identity.record_id,
                    "candidate_minus_baseline": {
                        name: float(cast(bool | int | float, candidate[name]))
                        - float(cast(bool | int | float, baseline[name]))
                        for name in metric_names
                    },
                }
            )
        report: dict[str, object] = {
            "report_version": "major_contract_prompt_v8_ab_v1",
            "experiment_id": experiment_id,
            "dataset": "dev_only",
            "record_count": len(identities),
            "frozen_test_touched": False,
            "model": model,
            "tested_at": datetime.now(UTC).isoformat(),
            "variants": {
                variant: {"prompt_version": values[0], "schema_version": values[1]}
                for variant, values in variants.items()
            },
            "hard_call_cap": hard_call_cap,
            "usage": ledger.usage.model_dump(mode="json"),
            "parent_contract_report": str(contract_report),
            "parent_contract_hash": hashlib.sha256(contract_report.read_bytes()).hexdigest(),
            "parent_contract_prompt_version": contract.get("prompt_version"),
            "arm_quality": {
                variant: quality.model_dump(mode="json")
                for variant, quality in arm_quality.items()
            },
            "paired_deltas": paired_deltas,
            "selection_rule": "all five major_contract rows from the frozen dev split",
            "claims": "dev paired comparison only; no frozen-test or production-quality claim",
        }
        _write_json(output_dir / "observations.json", observations)
        _write_json(report_path, report)
        return report
    except Exception:
        for run_id in run_ids.values():
            repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        delegate.close()
        if previous_key is None:
            os.environ.pop(llm_settings.api_key_env, None)
        else:
            os.environ[llm_settings.api_key_env] = previous_key
        engine.dispose()


def _execute_dev_prompt_ab(
    *,
    output_dir: Path,
    report_path: Path,
    contract_report: Path,
    model: str,
    experiment_id: str,
    settings: AppSettings,
    plan: ABPlan,
    identity_by_id: dict[str, SplitIdentity],
    contract: dict[str, object],
    api_key: str,
    llm_settings: LLMSettings,
    tested_at: datetime,
    engine: Engine,
    repository: Repository,
    rubric: RubricConfig,
    raw_index: dict[str, _RawRecord],
    ledger: _BudgetLedger,
) -> ABReport:
    gold = _gold()
    observations: list[ABObservation] = []
    predictions: dict[Literal["A", "B"], list[PredictionRecord]] = {"A": [], "B": []}
    record_metrics: dict[tuple[str, Literal["A", "B"]], ABMetrics] = {}
    run_ids = {
        variant: repository.start_run(
            "live", hashlib.sha256(f"{experiment_id}|{variant}".encode()).hexdigest()
        )
        for variant in ("A", "B")
    }
    runs = {
        "A": _run_metadata(
            run_id=run_ids["A"], model=model, tested_at=tested_at,
            prompt_version=EXTRACT_PROMPT_VERSION, schema_version="extraction.v1",
            rubric=rubric, settings=settings,
        ),
        "B": _run_metadata(
            run_id=run_ids["B"], model=model, tested_at=tested_at,
            prompt_version=CANDIDATE_EXTRACT_PROMPT_VERSION, schema_version="extraction.v2",
            rubric=rubric, settings=settings,
        ),
    }
    delegate = DeepSeekLLMAdapter(llm_settings)
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    try:
        for spec in plan.schedule("dev"):
            identity = identity_by_id[spec.record_id]
            logical_hash = _logical_hash(identity, model)
            adapter = ExperimentNoCacheAuditedAdapter(
                delegate,
                repository=repository,
                data_dir=settings.storage.data_dir,
                experiment_id=experiment_id,
                execution_id=run_ids[spec.variant],
                logical_input_hash=logical_hash,
                can_start_call=ledger.can_start,
                on_response=ledger.succeeded,
                on_failure=ledger.failed,
            )
            mark = adapter.mark()
            started = time.monotonic()
            try:
                prediction, _category, _outcome = _process_identity(
                    identity,
                    raw_index=raw_index,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    adapter=adapter,
                    run=runs[spec.variant],
                    rubric=rubric,
                    schema_version=spec.schema_version,
                    prompt_version=spec.prompt_version,
                    apply_rubric_proposal=spec.variant == "B",
                )
            except RecordProcessingError as exc:
                category = exc.predicted_category
                prediction = _failure_prediction(
                    identity, runs[spec.variant], category, exc.error_code
                )
            except Exception as exc:
                category = AnnouncementCategory.AMBIGUOUS
                prediction = _failure_prediction(
                    identity, runs[spec.variant], category, _safe_error_code(exc)
                )
            events = adapter.telemetry_since(mark)
            repair_count = min(1, sum(item.stage == "repair" for item in events))
            if prediction.repair_count != repair_count:
                prediction = prediction.model_copy(update={"repair_count": repair_count})
            predictions[spec.variant].append(prediction)
            provider_call_ids = adapter.provider_call_ids_since(mark)
            metrics = _single_record_metrics(gold, prediction)
            record_metrics[(identity.record_id, spec.variant)] = metrics
            observations.append(
                ABObservation(
                    experiment_id=experiment_id,
                    dataset="dev",
                    record_id=identity.record_id,
                    variant=spec.variant,
                    prompt_version=spec.prompt_version,
                    schema_version=spec.schema_version,
                    sequence=spec.sequence,
                    provider_call_id=(
                        provider_call_ids[0] if provider_call_ids else "failed-no-call"
                    ),
                    provider_call_count=max(1, len(provider_call_ids)),
                    logical_input_hash=logical_hash,
                    metrics=metrics,
                    repair_count=repair_count,
                    input_tokens=sum(item.input_tokens or 0 for item in events),
                    output_tokens=sum(item.output_tokens or 0 for item in events),
                    latency_ms=max(
                        int((time.monotonic() - started) * 1000),
                        sum(item.latency_ms for item in events),
                    ),
                )
            )
        arm_reports: dict[str, QualityEvaluationReport] = {}
        for variant in ("A", "B"):
            arm_report = evaluate_quality(
                gold,
                predictions[variant],
                split="dev",
                require_formal_shape=False,
                require_live=True,
            )
            arm_reports[variant] = arm_report
            _write_predictions(output_dir / f"predictions-{variant}.jsonl", predictions[variant])
            repository.finish_run(run_ids[variant])
        report = ABReport.from_observations(plan, observations)
        _write_json(
            output_dir / "observations.json",
            [item.model_dump(mode="json") for item in observations],
        )
        _write_json(
            report_path,
            {
                **report.model_dump(mode="json"),
                "budget": plan.budget.model_dump(mode="json"),
                "usage": ledger.usage.model_dump(mode="json"),
                "parent_contract_report": str(contract_report),
                "parent_contract_hash": hashlib.sha256(contract_report.read_bytes()).hexdigest(),
                "parent_contract_prompt_version": contract.get("prompt_version"),
                "arm_quality": {
                    variant: arm_report.model_dump(mode="json")
                    for variant, arm_report in arm_reports.items()
                },
                "per_record_metrics": {
                    f"{record_id}:{variant}": metrics.model_dump(mode="json")
                    for (record_id, variant), metrics in sorted(record_metrics.items())
                },
            },
        )
        return report
    except Exception:
        for run_id in run_ids.values():
            repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        delegate.close()
        if previous_key is None:
            os.environ.pop(llm_settings.api_key_env, None)
        else:
            os.environ[llm_settings.api_key_env] = previous_key
        engine.dispose()


def _direction_and_importance(prediction: PredictionRecord) -> tuple[str, float | None]:
    score = prediction.score_artifact if isinstance(prediction.score_artifact, dict) else {}
    direction = score.get("direction_decision")
    direction_value = direction.get("direction") if isinstance(direction, dict) else "uncertain"
    importance = score.get("importance")
    return str(direction_value), float(importance) if importance is not None else None


def _key_fact_hash(prediction: PredictionRecord) -> str:
    analysis = prediction.analysis if isinstance(prediction.analysis, dict) else {}
    payload = analysis.get("payload") if isinstance(analysis, dict) else None
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def select_stability_identities(
    identities: Iterable[SplitIdentity],
    gold: tuple[GoldRecord, ...],
    *,
    count: int = 10,
) -> tuple[SplitIdentity, ...]:
    """Deterministic dev subset, preserving all four classes where possible."""

    identity_map = {item.record_id: item for item in identities}
    category_by_id = {item.record_id: item.gold_category for item in gold if item.split == "dev"}
    selected: list[SplitIdentity] = []
    for category in (
        AnnouncementCategory.MAJOR_CONTRACT,
        AnnouncementCategory.EARNINGS_FORECAST,
        AnnouncementCategory.DIVIDEND_DISTRIBUTION,
        AnnouncementCategory.OWNERSHIP_CHANGE,
    ):
        for record_id in sorted(identity_map):
            if (
                category_by_id.get(record_id) == category
                and identity_map[record_id] not in selected
            ):
                selected.append(identity_map[record_id])
                if len(selected) == count:
                    return tuple(selected)
                break
    for record_id in sorted(identity_map):
        if identity_map[record_id] not in selected:
            selected.append(identity_map[record_id])
        if len(selected) == count:
            break
    return tuple(selected)


def run_candidate_challenge(
    *,
    source_ids: tuple[str, ...],
    output_dir: Path,
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    experiment_id: str = "candidate-challenge-v7",
    settings: AppSettings | None = None,
) -> dict[str, object]:
    """Run candidate-only dev challenge rows; frozen identities are rejected."""

    if not source_ids:
        raise ValueError("candidate challenge requires at least one dev source id")
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.json"
    if report_path.exists():
        raise FileExistsError("challenge output is append-only")
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    dev = load_split_identities(Path("evals/frozen_split_v1.json"), split="dev")
    frozen = load_split_identities(Path("evals/frozen_split_v1.json"), split="frozen_test")
    dev_by_id = {item.record_id: item for item in dev}
    if set(source_ids) & {item.record_id for item in frozen}:
        raise ValueError("frozen-test records are forbidden in candidate challenge")
    if set(source_ids) - set(dev_by_id):
        raise ValueError("candidate challenge source ids must be registered dev rows")
    identities = tuple(dev_by_id[item] for item in source_ids)
    contract, api_key, llm_settings, tested_at = _load_live_context(
        settings=settings,
        local_config=local_config,
        contract_report=contract_report,
        model=model,
    )
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    raw_index = _index_raw_records(settings.storage.data_dir, identities)
    ledger = _BudgetLedger(ExperimentBudget(), _shared_experiment_usage(repository))
    if not ledger.can_start():
        engine.dispose()
        raise RuntimeError("EXPERIMENT_SHARED_BUDGET_STOPPED")
    run_id = repository.start_run(
        "live", hashlib.sha256(f"{experiment_id}|challenge".encode()).hexdigest()
    )
    run = _run_metadata(
        run_id=run_id,
        model=model,
        tested_at=tested_at,
        prompt_version=CANDIDATE_EXTRACT_PROMPT_VERSION,
        schema_version="extraction.v2",
        rubric=rubric,
        settings=settings,
    )
    predictions: list[PredictionRecord] = []
    provider_call_ids: list[str] = []
    delegate = DeepSeekLLMAdapter(llm_settings)
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    try:
        for identity in identities:
            adapter = ExperimentNoCacheAuditedAdapter(
                delegate,
                repository=repository,
                data_dir=settings.storage.data_dir,
                experiment_id=experiment_id,
                execution_id=run_id,
                logical_input_hash=_logical_hash(identity, model),
                can_start_call=ledger.can_start,
                on_response=ledger.succeeded,
                on_failure=ledger.failed,
            )
            try:
                prediction, _category, _outcome = _process_identity(
                    identity,
                    raw_index=raw_index,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    adapter=adapter,
                    run=run,
                    rubric=rubric,
                    schema_version="extraction.v2",
                    prompt_version=CANDIDATE_EXTRACT_PROMPT_VERSION,
                    apply_rubric_proposal=True,
                )
            except RecordProcessingError as exc:
                prediction = _failure_prediction(
                    identity, run, exc.predicted_category, exc.error_code
                )
            except Exception as exc:
                prediction = _failure_prediction(
                    identity,
                    run,
                    AnnouncementCategory.AMBIGUOUS,
                    _safe_error_code(exc),
                )
            predictions.append(prediction)
            provider_call_ids.extend(adapter.provider_call_ids_since(0))
        quality = evaluate_quality(
            tuple(item for item in _gold() if item.record_id in source_ids),
            predictions,
            split="dev",
            require_formal_shape=False,
            require_live=True,
        )
        result: dict[str, object] = {
            "experiment_id": experiment_id,
            "record_ids": source_ids,
            "record_count": len(source_ids),
            "provider_call_ids": provider_call_ids,
            "usage": ledger.usage.model_dump(mode="json"),
            "quality": quality.model_dump(mode="json"),
            "parent_contract_hash": hashlib.sha256(contract_report.read_bytes()).hexdigest(),
            "parent_contract_prompt_version": contract.get("prompt_version"),
        }
        _write_predictions(output_dir / "predictions.jsonl", predictions)
        _write_json(report_path, result)
        repository.finish_run(run_id)
        return result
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


def run_candidate_stability(
    *,
    split_path: Path = Path("evals/frozen_split_v1.json"),
    output_dir: Path = Path("evals/experiments/stability-v7"),
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    experiment_id: str = "stability-v7",
    candidate_decision: Path = Path("evals/reports/candidate-v7-decision-20260813.json"),
    settings: AppSettings | None = None,
) -> StabilityReport:
    """Run 10 dev announcements three times each with actual no-cache calls."""

    decision: object = json.loads(candidate_decision.read_text(encoding="utf-8"))
    if not isinstance(decision, dict) or decision.get("promoted") is not True:
        raise RuntimeError("CANDIDATE_NOT_PROMOTED")
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.json"
    if report_path.exists():
        raise FileExistsError("stability output is append-only; choose another output directory")
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    all_dev = load_split_identities(split_path, split="dev")
    frozen = load_split_identities(split_path, split="frozen_test")
    gold = _gold()
    selected = select_stability_identities(all_dev, gold)
    plan = StabilityPlan(
        experiment_id=experiment_id,
        record_ids=tuple(item.record_id for item in selected),
        frozen_record_ids=tuple(item.record_id for item in frozen),
    )
    _contract, api_key, llm_settings, tested_at = _load_live_context(
        settings=settings, local_config=local_config, contract_report=contract_report, model=model
    )
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    raw_index = _index_raw_records(settings.storage.data_dir, selected)
    budget = ExperimentBudget()
    ledger = _BudgetLedger(budget, _shared_experiment_usage(repository))
    # Candidate may perform extract + one repair + one semantic proposal.
    minimum_required_calls = len(selected) * plan.repetitions * 3
    if ledger.usage.calls + minimum_required_calls > budget.max_calls:
        engine.dispose()
        raise RuntimeError("EXPERIMENT_SHARED_BUDGET_INSUFFICIENT_FOR_STABILITY")
    observations: list[StabilityObservation] = []
    predictions: list[PredictionRecord] = []
    run_id = repository.start_run(
        "live", hashlib.sha256(experiment_id.encode()).hexdigest()
    )
    run = _run_metadata(
        run_id=run_id, model=model, tested_at=tested_at,
        prompt_version=CANDIDATE_EXTRACT_PROMPT_VERSION, schema_version="extraction.v2",
        rubric=rubric, settings=settings,
    )
    delegate = DeepSeekLLMAdapter(llm_settings)
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    try:
        sequence = 0
        for identity in selected:
            logical_hash = _logical_hash(identity, model)
            for repetition in range(1, 4):
                sequence += 1
                adapter = ExperimentNoCacheAuditedAdapter(
                    delegate,
                    repository=repository,
                    data_dir=settings.storage.data_dir,
                    experiment_id=experiment_id,
                    execution_id=run_id,
                    logical_input_hash=logical_hash,
                    can_start_call=ledger.can_start,
                    on_response=ledger.succeeded,
                    on_failure=ledger.failed,
                )
                try:
                    prediction, category, _outcome = _process_identity(
                        identity,
                        raw_index=raw_index,
                        repository=repository,
                        data_dir=settings.storage.data_dir,
                        adapter=adapter,
                        run=run,
                        rubric=rubric,
                        schema_version="extraction.v2",
                        prompt_version=CANDIDATE_EXTRACT_PROMPT_VERSION,
                        apply_rubric_proposal=True,
                    )
                except RecordProcessingError as exc:
                    category = exc.predicted_category
                    prediction = _failure_prediction(identity, run, category, exc.error_code)
                except Exception as exc:
                    category = AnnouncementCategory.AMBIGUOUS
                    prediction = _failure_prediction(identity, run, category, _safe_error_code(exc))
                predictions.append(prediction)
                provider_call_ids = adapter.provider_call_ids_since(0)
                direction, importance = _direction_and_importance(prediction)
                observations.append(
                    StabilityObservation(
                        experiment_id=experiment_id,
                        record_id=identity.record_id,
                        repetition=repetition,
                        logical_input_hash=logical_hash,
                        provider_call_id=(
                            provider_call_ids[0]
                            if provider_call_ids
                            else f"failed-{sequence}"
                        ),
                        provider_call_ids=provider_call_ids or (f"failed-{sequence}",),
                        category=category.value,
                        direction=cast(
                            Literal["positive", "negative", "neutral", "mixed", "uncertain"],
                            direction,
                        ),
                        key_fact_hash=_key_fact_hash(prediction),
                        importance=importance,
                    )
                )
        report = StabilityReport.from_observations(plan, observations)
        _write_predictions(output_dir / "predictions.jsonl", predictions)
        _write_json(
            output_dir / "observations.json",
            [item.model_dump(mode="json") for item in observations],
        )
        _write_json(
            report_path,
            {
                **report.model_dump(mode="json"),
                "budget": budget.model_dump(mode="json"),
                "usage": ledger.usage.model_dump(mode="json"),
                "candidate_frozen_at": datetime.now(UTC).isoformat(),
            },
        )
        repository.finish_run(run_id)
        return report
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


__all__ = [
    "rescore_dev_prompt_ab",
    "run_candidate_challenge",
    "run_candidate_stability",
    "run_dev_prompt_ab",
    "select_stability_identities",
]
