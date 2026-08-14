"""Self-contained synthetic offline corpus and Replay pipeline."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pymupdf

from app.adapters.llm.replay import ReplayLLMAdapter
from app.config import AppSettings
from app.domain.enums import AnnouncementCategory
from app.pipeline.classify import classify_announcement
from app.pipeline.extract import (
    _candidate_failures,
    build_extraction_request,
    extract_with_replay,
)
from app.pipeline.parse import parse_pdf
from app.pipeline.repair import build_repair_request
from app.pipeline.score import align_analysis_validation, score_analysis
from app.rubric import load_rubric
from app.storage.db import build_engine, upgrade_database
from app.storage.repository import Repository


def _candidate(
    value: Any = None,
    evidence_text: str | None = None,
    *,
    unit: str | None = None,
    missing_reason: str = "source_missing",
) -> dict[str, Any]:
    if value is None:
        return {
            "value_raw": None,
            "value_normalized": None,
            "unit": unit,
            "missing_reason": missing_reason,
            "normalization_notes": [],
        }
    return {
        "value_raw": evidence_text,
        "value_normalized": value,
        "unit": unit,
        "evidence_text": evidence_text,
        "normalization_notes": [],
    }


SYNTHETIC_CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "offline-earnings-001",
        "category": "earnings_forecast",
        "title": "示例股份有限公司2025年度业绩预告",
        "issuer": "示例股份有限公司",
        "code": "000001",
        "date": "2026-01-10",
        "body": (
            "示例股份有限公司2025年度业绩预告\n证券代码：000001\n"
            "示例股份有限公司预计2025年度归属于上市公司股东的净利润为100000000元至130000000元。\n"
            "归属于上市公司股东的净利润同比增长50%至80%。\n"
            "变动原因为主营业务收入增长。本次业绩预告未经审计。\n2026-01-10"
        ),
        "payload": {
            "period": _candidate("2025-年度", "预计2025年度"),
            "primary_metric": _candidate("attributable_net_profit", "归属于上市公司股东的净利润"),
            "forecast_lower": _candidate(
                "100000000", "净利润为100000000元至130000000元", unit="CNY_yuan"
            ),
            "forecast_upper": _candidate(
                "130000000", "净利润为100000000元至130000000元", unit="CNY_yuan"
            ),
            "currency_unit": _candidate("CNY", "100000000元"),
            "yoy_lower": _candidate("0.50", "同比增长50%至80%", unit="ratio"),
            "yoy_upper": _candidate("0.80", "同比增长50%至80%", unit="ratio"),
            "change_state": _candidate("increase", "同比增长50%至80%"),
            "change_reason": _candidate("主营业务收入增长", "变动原因为主营业务收入增长"),
            "accounting_status": _candidate("unaudited", "本次业绩预告未经审计"),
            "prior_period_value": _candidate(unit="CNY_yuan"),
            "small_base_guard_reason": None,
        },
    },
    {
        "id": "offline-contract-001",
        "category": "major_contract",
        "title": "示例科技股份有限公司关于签订重大合同的公告",
        "issuer": "示例科技股份有限公司",
        "code": "600001",
        "date": "2026-01-11",
        "body": (
            "示例科技股份有限公司关于签订重大合同的公告\n证券代码：600001\n"
            "示例科技股份有限公司作为卖方与示例客户有限公司签订设备供应合同。\n"
            "合同标的为新能源生产设备，合同金额为人民币250000000元，占公司最近年度经审计营业收入的25%。\n"
            "合同已生效且正在履行，不存在生效先决条件，履约期为两年。\n"
            "本次交易不构成关联交易，履约不确定性较低。\n2026-01-11"
        ),
        "payload": {
            "issuer_role": _candidate("seller", "作为卖方"),
            "counterparty": _candidate("示例客户有限公司", "与示例客户有限公司签订"),
            "subject": _candidate("新能源生产设备", "合同标的为新能源生产设备"),
            "amount": _candidate("250000000", "合同金额为人民币250000000元", unit="CNY_yuan"),
            "currency": _candidate("CNY", "合同金额为人民币250000000元"),
            "revenue_ratio": _candidate("0.25", "营业收入的25%", unit="ratio"),
            "binding_status": _candidate("in_performance", "合同已生效且正在履行"),
            "effective_conditions": _candidate([], "不存在生效先决条件"),
            "term": _candidate("两年", "履约期为两年"),
            "related_party": _candidate("no", "不构成关联交易"),
            "performance_uncertainty": _candidate("low", "履约不确定性较低"),
            "materiality_basis": None,
        },
    },
    {
        "id": "offline-dividend-001",
        "category": "dividend_distribution",
        "title": "示例制造股份有限公司2025年度利润分配预案公告",
        "issuer": "示例制造股份有限公司",
        "code": "300001",
        "date": "2026-01-12",
        "body": (
            "示例制造股份有限公司2025年度利润分配预案公告\n证券代码：300001\n"
            "以公司总股本100000000股为基数，每10股派发现金红利3元（含税），不送股，不转增。\n"
            "本预案已经董事会审议通过，尚需股东大会批准。\n2026-01-12"
        ),
        "payload": {
            "record_year": _candidate("2025", "2025年度利润分配"),
            "base_shares": _candidate("100000000", "总股本100000000股", unit="share"),
            "cash_per_10": _candidate("3", "每10股派发现金红利3元", unit="CNY_per_10_shares"),
            "bonus_per_10": _candidate("0", "不送股", unit="share_per_10"),
            "conversion_per_10": _candidate("0", "不转增", unit="share_per_10"),
            "stage": _candidate("board_approved", "已经董事会审议通过"),
            "key_dates": {
                "record_date": _candidate(),
                "ex_date": _candidate(),
                "payment_date": _candidate(),
            },
            "tax_note": _candidate("含税", "现金红利3元（含税）"),
            "distribution_scope": _candidate(),
        },
    },
    {
        "id": "offline-ownership-001",
        "category": "ownership_change",
        "title": "示例能源股份有限公司股东权益变动公告",
        "issuer": "示例能源股份有限公司",
        "code": "601001",
        "date": "2026-01-13",
        "body": (
            "示例能源股份有限公司股东权益变动公告\n证券代码：601001\n"
            "公司持股5%以上股东示例投资有限公司通过大宗交易减持1000000股。\n"
            "持股比例由8%变为6.5%，本次变动比例为1.5%。本次减持已完成，未跨越5%权益披露线。\n"
            "减持原因系股东自身资金安排。\n2026-01-13"
        ),
        "payload": {
            "holder": _candidate("示例投资有限公司", "股东示例投资有限公司"),
            "holder_role": _candidate("major_shareholder", "持股5%以上股东"),
            "action": _candidate("decrease", "减持1000000股"),
            "shares": _candidate("1000000", "减持1000000股", unit="share"),
            "ratio_before": _candidate("0.08", "持股比例由8%变为6.5%", unit="ratio"),
            "ratio_after": _candidate("0.065", "持股比例由8%变为6.5%", unit="ratio"),
            "change_ratio": _candidate("0.015", "本次变动比例为1.5%", unit="ratio"),
            "method": _candidate("block_trade", "通过大宗交易减持"),
            "price_or_range": {
                "lower": _candidate(),
                "upper": _candidate(),
                "currency": _candidate(),
            },
            "completion_status": _candidate("completed", "本次减持已完成"),
            "threshold_crossing": _candidate("none", "未跨越5%权益披露线"),
            "purpose_or_reason": _candidate("股东自身资金安排", "减持原因系股东自身资金安排"),
        },
    },
)


def _write_pdf(path: Path, case: dict[str, Any]) -> None:
    document: Any = pymupdf.open()  # type: ignore[no-untyped-call]
    try:
        page = document.new_page(width=595, height=842)
        page.insert_textbox(
            pymupdf.Rect(50, 50, 545, 792),  # type: ignore[no-untyped-call]
            case["body"],
            fontname="china-s",
            fontsize=8,
            lineheight=1.5,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        document.save(path)
    finally:
        document.close()


def _missing_replay_fact(payload: dict[str, Any], field_path: str) -> dict[str, Any]:
    candidate: Any = payload
    for part in field_path.split("."):
        candidate = candidate[part]
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": candidate.get("unit") if isinstance(candidate, dict) else None,
        "evidence_text": None,
        "missing_reason": "model_missing",
        "normalization_notes": ["offline replay strict-evidence fallback"],
    }


def run_offline_demo(
    settings: AppSettings | None = None,
    *,
    reset: bool = False,
    case_ids: set[str] | None = None,
) -> dict[str, Any]:
    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    if reset and settings.storage.database_path.exists():
        settings.storage.database_path.unlink()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    run_id = repository.start_run("replay", hashlib.sha256(b"offline-demo-v1").hexdigest())
    rubric = load_rubric(settings.rubric_path)
    rubric_hash = hashlib.sha256(settings.rubric_path.read_bytes()).hexdigest()
    fixture_payloads: dict[str, dict[str, Any]] = {}
    prepared: list[tuple[dict[str, Any], Path, Any]] = []
    fixture_dir = settings.storage.data_dir / "fixtures" / "offline_v2"
    selected_cases = tuple(
        case for case in SYNTHETIC_CASES if case_ids is None or case["id"] in case_ids
    )
    unknown_ids = (case_ids or set()) - {case["id"] for case in SYNTHETIC_CASES}
    if unknown_ids:
        raise ValueError(f"unknown offline fixture ids: {sorted(unknown_ids)}")
    for case in selected_cases:
        fixture_pdf = fixture_dir / f"{case['id']}.pdf"
        if not fixture_pdf.exists():
            _write_pdf(fixture_pdf, case)
        parsed = parse_pdf(fixture_pdf)
        request = build_extraction_request(
            parsed,
            AnnouncementCategory(case["category"]),
            model="replay-fixture-v1",
        )
        fixture_payloads[request.fingerprint()] = {
            "predicted_category": case["category"],
            "payload": case["payload"],
        }
        failed_fields, error_codes = _candidate_failures(
            parsed, AnnouncementCategory(case["category"]), case["payload"]
        )
        if failed_fields:
            repair_request = build_repair_request(
                original_payload=case["payload"],
                failed_fields=failed_fields,
                error_codes=error_codes,
                allowed_evidence_ids=tuple(page.text_hash for page in parsed.pages),
                evidence_text=parsed.full_text,
                model="replay-fixture-v1",
                target_category=case["category"],
            )
            fixture_payloads[repair_request.fingerprint()] = {
                "fields": {
                    field: _missing_replay_fact(case["payload"], field) for field in failed_fields
                }
            }
        prepared.append((case, fixture_pdf, parsed))
    adapter = ReplayLLMAdapter(fixture_payloads)
    outputs: list[dict[str, Any]] = []
    try:
        for case, fixture_pdf, parsed in prepared:
            content_hash = parsed.content_sha256
            cas_path = (
                settings.storage.cas_dir / "sha256" / content_hash[:2] / f"{content_hash}.pdf"
            )
            cas_path.parent.mkdir(parents=True, exist_ok=True)
            if not cas_path.exists():
                partial_dir = settings.storage.cas_dir / ".partial" / run_id
                partial_dir.mkdir(parents=True, exist_ok=True)
                partial_path = partial_dir / f"{content_hash}.partial"
                shutil.copyfile(fixture_pdf, partial_path)
                if partial_path.stat().st_dev != cas_path.parent.stat().st_dev:
                    raise RuntimeError("offline partial and CAS must share a volume")
                os.replace(partial_path, cas_path)
            published_at = datetime.fromisoformat(f"{case['date']}T09:00:00+08:00").astimezone(UTC)
            version_id, new_version = repository.register_pdf_version(
                source="offline_fixture",
                source_announcement_id=case["id"],
                issuer_code=case["code"],
                source_url=f"https://offline.invalid/{case['id']}",
                pdf_url=f"https://offline.invalid/{case['id']}.pdf",
                content_sha256=content_hash,
                pdf_path=cas_path,
                published_at=published_at,
            )
            request_fingerprint = build_extraction_request(
                parsed,
                AnnouncementCategory(case["category"]),
                model="replay-fixture-v1",
            ).fingerprint()
            cache_key = hashlib.sha256(f"{request_fingerprint}|{rubric_hash}".encode()).hexdigest()
            cached = repository.get_result(version_id, cache_key=cache_key)
            if cached is not None:
                outputs.append(
                    {
                        "id": case["id"],
                        "category": cached.analysis.predicted_category,
                        "status": cached.score.score_status,
                        "importance": cached.score.importance,
                        "cache_hit": True,
                    }
                )
                continue
            repository.persist_document(version_id, parsed)
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="downloaded",
                status="succeeded",
                input_hash=content_hash,
                output_hash=content_hash,
            )
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="text_extracted",
                status="succeeded",
                input_hash=content_hash,
                output_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
            )
            classified = classify_announcement(case["title"], parsed.full_text)
            expected = AnnouncementCategory(case["category"])
            if classified != expected:
                raise RuntimeError(
                    f"offline classification mismatch for {case['id']}: {classified}"
                )
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="classified",
                status="succeeded",
                input_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                output_hash=hashlib.sha256(classified.value.encode()).hexdigest(),
            )
            raw_response_hash = hashlib.sha256(
                json.dumps(case, ensure_ascii=False, sort_keys=True, default=str).encode()
            ).hexdigest()
            analysis, _fingerprint = extract_with_replay(
                document=parsed,
                title=case["title"],
                category=classified,
                source_metadata={
                    "source": "offline_fixture",
                    "source_announcement_id": case["id"],
                    "source_url": f"https://offline.invalid/{case['id']}",
                    "pdf_url": f"https://offline.invalid/{case['id']}.pdf",
                    "issuer_name": case["issuer"],
                    "issuer_code": case["code"],
                    "sign_date": case["date"],
                    "publish_at": published_at.isoformat(),
                    "raw_response_sha256": raw_response_hash,
                    "announcement_version_id": version_id,
                    "source_query_category": None,
                },
                adapter=adapter,
            )
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="structured",
                status="succeeded",
                input_hash=request_fingerprint,
                output_hash=hashlib.sha256(analysis.model_dump_json().encode()).hexdigest(),
            )
            usable = sum(page.quality.usable for page in parsed.pages)
            page_quality = usable / parsed.page_count
            score = score_analysis(
                analysis,
                rubric,
                text_quality=page_quality,
                page_coverage=page_quality,
            )
            analysis = align_analysis_validation(analysis, score)
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="validated",
                status="succeeded",
                input_hash=hashlib.sha256(analysis.model_dump_json().encode()).hexdigest(),
                output_hash=hashlib.sha256(
                    analysis.validation.model_dump_json().encode()
                ).hexdigest(),
            )
            repository.persist_analysis_and_score(
                run_id=run_id,
                version_id=version_id,
                analysis=analysis,
                score=score,
            )
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="scored",
                status="succeeded",
                input_hash=hashlib.sha256(
                    analysis.validation.model_dump_json().encode()
                ).hexdigest(),
                output_hash=score.calculation_trace_hash,
            )
            repository.record_stage(
                run_id=run_id,
                version_id=version_id,
                stage="completed",
                status="succeeded",
                input_hash=cache_key,
                output_hash=score.calculation_trace_hash,
            )
            outputs.append(
                {
                    "id": case["id"],
                    "category": classified.value,
                    "status": score.score_status.value,
                    "importance": score.importance,
                    "new_version": new_version,
                    "cache_hit": False,
                }
            )
        repository.finish_run(run_id)
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        engine.dispose()
    return {
        "mode": "replay",
        "source": "synthetic_offline_fixture",
        "processed": len(outputs),
        "replay_fixture_reads": adapter.fixture_reads,
        "results": outputs,
    }
