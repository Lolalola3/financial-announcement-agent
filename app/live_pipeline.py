"""Explicit real-CNINFO to DeepSeek extraction, validation and scoring workflow."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.adapters.llm.audited import AuditedCachedLLMAdapter
from app.adapters.llm.deepseek import DeepSeekLLMAdapter
from app.adapters.sources.cninfo import CANDIDATE_CATEGORY_CODES
from app.config import AppSettings, LLMSettings
from app.domain.enums import AnnouncementCategory
from app.live_llm import (
    is_full_contract_report,
    load_deepseek_local_profile,
    load_valid_contract_report,
)
from app.pipeline.classify import classify_announcement
from app.pipeline.extract import (
    EXTRACT_PROMPT_VERSION,
    build_extraction_request,
    extract_with_adapter,
)
from app.pipeline.parse import ParsedDocument, parse_pdf
from app.pipeline.score import align_analysis_validation, score_analysis
from app.rubric import load_rubric
from app.storage.db import build_engine, upgrade_database
from app.storage.repository import Repository

DEFAULT_LIVE_SOURCE_IDS: tuple[str, ...] = (
    "1225436137",
    "1225385228",
    "1225460462",
    "1225463946",
)
PIPELINE_VALIDATION_VERSION = "real_pipeline_evidence_v5"

_ARABIC_DATE = re.compile(
    r"(?P<raw>20\d{2}\s*年\s*(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日)"
)
_CHINESE_DATE = re.compile(
    r"(?P<raw>(?P<year>[〇零一二三四五六七八九]{4})年"
    r"(?P<month>[〇零一二三四五六七八九十]{1,3})月"
    r"(?P<day>[〇零一二三四五六七八九十]{1,3})日)"
)
_DIGITS = {
    "\u3007": 0,
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _chinese_number(value: str) -> int:
    if "十" not in value:
        return int("".join(str(_DIGITS[item]) for item in value))
    head, _, tail = value.partition("十")
    return (_DIGITS[head] if head else 1) * 10 + (_DIGITS[tail] if tail else 0)


def parse_sign_date(document: ParsedDocument) -> tuple[date | None, str | None]:
    """Return the last locatable PDF date, covering Arabic and common Chinese forms."""

    matches: list[tuple[int, int, date, str]] = []
    for page in document.pages:
        for match in _ARABIC_DATE.finditer(page.normalized_text):
            try:
                parsed = date(
                    int(match.group("raw")[:4]),
                    int(match.group("month")),
                    int(match.group("day")),
                )
            except ValueError:
                continue
            matches.append((page.page, match.start(), parsed, match.group("raw")))
        for match in _CHINESE_DATE.finditer(page.normalized_text):
            try:
                year = int("".join(str(_DIGITS[item]) for item in match.group("year")))
                parsed = date(
                    year,
                    _chinese_number(match.group("month")),
                    _chinese_number(match.group("day")),
                )
            except (KeyError, ValueError):
                continue
            matches.append((page.page, match.start(), parsed, match.group("raw")))
    if not matches:
        return None, None
    _page, _offset, parsed, raw = max(matches, key=lambda item: (item[0], item[1]))
    return parsed, raw


def _title_from_pdf(
    document: ParsedDocument,
    source_title: str,
    category: AnnouncementCategory,
) -> str:
    if any(source_title in page.normalized_text for page in document.pages):
        return source_title
    keywords = {
        AnnouncementCategory.EARNINGS_FORECAST: ("业绩预告", "业绩预增", "业绩预盈"),
        AnnouncementCategory.MAJOR_CONTRACT: ("重大合同", "签订合同", "中标"),
        AnnouncementCategory.DIVIDEND_DISTRIBUTION: ("权益分派", "利润分配"),
        AnnouncementCategory.OWNERSHIP_CHANGE: ("减持股份", "权益变动", "增持"),
    }[category]
    lines = [
        line.strip() for line in document.pages[0].normalized_text.splitlines() if line.strip()
    ]
    candidates = [line for line in lines[:30] if any(keyword in line for keyword in keywords)]
    if not candidates:
        raise ValueError("no locatable PDF title/category anchor")
    selected = max(candidates, key=len)
    if selected not in document.pages[0].normalized_text:
        raise ValueError("PDF title/category anchor is not an exact contiguous span")
    return selected


def _raw_provenance(data_dir: Path, source_id: str) -> tuple[str, str]:
    for path in sorted((data_dir / "raw" / "source" / "cninfo").rglob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        records = value.get("announcements") if isinstance(value, dict) else None
        if not isinstance(records, list):
            continue
        for index, record in enumerate(records):
            if isinstance(record, dict) and str(record.get("announcementId")) == source_id:
                return (
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    f"/announcements/{index}/announcementTime",
                )
    raise ValueError("selected announcement has no append-only raw source provenance")


def _pipeline_cache_key(
    *,
    request_fingerprint: str,
    candidate: dict[str, Any],
    settings: AppSettings,
) -> str:
    metadata = {
        key: str(candidate.get(key))
        for key in (
            "version_id",
            "source_announcement_id",
            "title",
            "issuer_code",
            "issuer_name",
            "published_at",
            "manifest_sha256",
        )
    }
    payload = {
        "request_fingerprint": request_fingerprint,
        "source_metadata": metadata,
        "parser_version": settings.parser_version,
        "classifier_version": "title_body_rules_v1",
        "pipeline_validation_version": PIPELINE_VALIDATION_VERSION,
        "rubric_sha256": hashlib.sha256(settings.rubric_path.read_bytes()).hexdigest(),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def run_live_pipeline(
    *,
    source_ids: tuple[str, ...] = DEFAULT_LIVE_SOURCE_IDS,
    local_config: Path = Path("config/llm.local.toml"),
    contract_report: Path = Path("evals/reports/deepseek-contract-live-v6.json"),
    model: str = "deepseek-v4-flash",
    settings: AppSettings | None = None,
    _full_suite_bootstrap: bool = False,
) -> dict[str, Any]:
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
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
    if contract is None or (not is_full_contract_report(contract) and not _full_suite_bootstrap):
        raise ValueError("full exact-model contract report is missing or mismatched")
    if _full_suite_bootstrap and contract.get("suite_scope") != "minimum_json_classification":
        raise ValueError("full-suite bootstrap requires the minimum exact-model contract")
    if not _full_suite_bootstrap and contract.get("prompt_version") != EXTRACT_PROMPT_VERSION:
        raise ValueError("full contract does not match the active extraction prompt")
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    candidates = repository.list_live_candidates(
        data_dir=settings.storage.data_dir,
        source_ids=source_ids,
        limit=len(source_ids),
    )
    by_id = {str(item["source_announcement_id"]): item for item in candidates}
    missing = [source_id for source_id in source_ids if source_id not in by_id]
    if missing:
        engine.dispose()
        raise ValueError(f"real source candidates are missing: {missing}")
    run_hash = hashlib.sha256(
        json.dumps(
            {"source_ids": source_ids, "model": model, "prompt": EXTRACT_PROMPT_VERSION},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    run_id = repository.start_run("live", run_hash)
    rubric = load_rubric(settings.rubric_path)
    outputs: list[dict[str, Any]] = []
    previous_key = os.environ.get(llm_settings.api_key_env)
    os.environ[llm_settings.api_key_env] = api_key
    llm_settings = llm_settings.model_copy(
        update={
            "exact_model_validated": True,
            "tested_at": contract["tested_at"],
        }
    )
    delegate = DeepSeekLLMAdapter(llm_settings)
    adapter = AuditedCachedLLMAdapter(
        delegate,
        repository=repository,
        data_dir=settings.storage.data_dir,
    )
    try:
        for source_id in source_ids:
            candidate = by_id[source_id]
            pdf_path = settings.storage.data_dir / str(candidate["relative_path"])
            parsed = parse_pdf(pdf_path)
            if parsed.content_sha256 != str(candidate["content_sha256"]):
                raise ValueError("CAS content does not match the immutable version hash")
            category = classify_announcement(str(candidate["title"]), parsed.full_text)
            expected = AnnouncementCategory(str(candidate["category"]))
            if category != expected:
                raise ValueError(f"rule category mismatch for {source_id}")
            title = _title_from_pdf(parsed, str(candidate["title"]), category)
            sign_date, sign_date_raw = parse_sign_date(parsed)
            raw_hash, publish_pointer = _raw_provenance(settings.storage.data_dir, source_id)
            request = build_extraction_request(parsed, category, model=model)
            cache_key = _pipeline_cache_key(
                request_fingerprint=request.fingerprint(),
                candidate=candidate,
                settings=settings,
            )
            cached = repository.get_result(str(candidate["version_id"]), cache_key=cache_key)
            if cached is not None:
                repository.record_stage(
                    run_id=run_id,
                    version_id=str(candidate["version_id"]),
                    stage="cache_hit",
                    status="succeeded",
                    input_hash=hashlib.sha256(f"{cache_key}|{run_id}".encode()).hexdigest(),
                    output_hash=cached.score.calculation_trace_hash,
                )
                outputs.append(
                    {
                        "source_announcement_id": source_id,
                        "category": cached.analysis.predicted_category,
                        "score_status": cached.score.score_status,
                        "importance": cached.score.importance,
                        "quality_score": cached.score.final_quality_score,
                        "cache_hit": True,
                    }
                )
                continue
            fingerprint_start = len(adapter.request_fingerprints)
            analysis, generation_fingerprint = extract_with_adapter(
                document=parsed,
                title=title,
                category=category,
                source_metadata={
                    "source": "cninfo",
                    "source_announcement_id": source_id,
                    "source_url": candidate["source_url"],
                    "pdf_url": candidate["pdf_url"],
                    "issuer_name": candidate["issuer_name"],
                    "issuer_code": candidate["issuer_code"],
                    "sign_date": sign_date.isoformat() if sign_date else None,
                    "sign_date_raw": sign_date_raw,
                    "publish_at": datetime.fromisoformat(str(candidate["published_at"]))
                    .replace(tzinfo=UTC)
                    .isoformat(),
                    "raw_response_sha256": raw_hash,
                    "publish_at_source_record_path": publish_pointer,
                    "announcement_version_id": candidate["version_id"],
                    "source_query_category": CANDIDATE_CATEGORY_CODES[category.value],
                    "model_tested_at": contract["tested_at"],
                },
                adapter=adapter,
                model=model,
            )
            if analysis.extraction_metadata.model_id != model:
                raise ValueError("DeepSeek response model does not match the frozen exact model")
            usable = sum(page.quality.usable for page in parsed.pages)
            score = score_analysis(
                analysis,
                rubric,
                text_quality=Decimal(usable) / Decimal(parsed.page_count),
                page_coverage=Decimal(len(parsed.coverage_pages)) / Decimal(parsed.page_count),
            )
            analysis = align_analysis_validation(analysis, score)
            repository.persist_analysis_and_score(
                run_id=run_id,
                version_id=str(candidate["version_id"]),
                analysis=analysis,
                score=score,
            )
            repository.link_model_generations(
                tuple(adapter.request_fingerprints[fingerprint_start:]), analysis.analysis_id
            )
            repository.record_stage(
                run_id=run_id,
                version_id=str(candidate["version_id"]),
                stage="structured",
                status="succeeded",
                input_hash=cache_key,
                output_hash=hashlib.sha256(analysis.model_dump_json().encode()).hexdigest(),
            )
            repository.record_stage(
                run_id=run_id,
                version_id=str(candidate["version_id"]),
                stage="validated",
                status="succeeded",
                input_hash=cache_key,
                output_hash=hashlib.sha256(
                    analysis.validation.model_dump_json().encode()
                ).hexdigest(),
            )
            repository.record_stage(
                run_id=run_id,
                version_id=str(candidate["version_id"]),
                stage="scored",
                status="succeeded",
                input_hash=cache_key,
                output_hash=score.calculation_trace_hash,
            )
            repository.record_stage(
                run_id=run_id,
                version_id=str(candidate["version_id"]),
                stage="completed",
                status="succeeded",
                input_hash=cache_key,
                output_hash=score.calculation_trace_hash,
            )
            outputs.append(
                {
                    "source_announcement_id": source_id,
                    "category": category.value,
                    "analysis_id": analysis.analysis_id,
                    "generation_fingerprint": generation_fingerprint,
                    "score_status": score.score_status.value,
                    "importance": score.importance,
                    "quality_score": score.final_quality_score,
                    "score_coverage": score.score_coverage,
                    "cache_hit": False,
                }
            )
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
    return {
        "mode": "live",
        "source": "cninfo",
        "model": model,
        "run_id": run_id,
        "processed": len(outputs),
        "provider_calls": adapter.provider_calls,
        "generation_cache_hits": adapter.cache_hits,
        "results": outputs,
    }
