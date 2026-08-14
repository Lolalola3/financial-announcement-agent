from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.quality_evaluation import (
    EvidenceAdjudicationSet,
    GoldRecord,
    PredictionRecord,
    evaluate_quality,
    load_gold_jsonl,
    load_prediction_jsonl,
    validate_gold_corpus,
)
from tests.unit.test_domain_models import _score_artifact_data

SHA_A = "a" * 64
SHA_B = "b" * 64
EVIDENCE_TEXT = "归属于上市公司股东的净利润预计为一百万元"


def _evidence(field_path: str, *, evidence_text: str = EVIDENCE_TEXT) -> dict[str, Any]:
    return {
        "evidence_id": f"ev-{field_path.replace('/', '-')}",
        "field_path": field_path,
        "page": 1,
        "evidence_text": evidence_text,
        "bbox": None,
        "text_extraction_method": "native_text",
        "source_text_hash": SHA_B,
        "locatable": True,
    }


def _present(
    value: object,
    field_path: str,
    *,
    unit: str | None = None,
    evidence_text: str = EVIDENCE_TEXT,
) -> dict[str, Any]:
    return {
        "value_raw": str(value),
        "value_normalized": value,
        "unit": unit,
        "evidence": [_evidence(field_path, evidence_text=evidence_text)],
        "missing_reason": None,
        "normalization_notes": [],
    }


def _missing(*, unit: str | None = None) -> dict[str, Any]:
    return {
        "value_raw": None,
        "value_normalized": None,
        "unit": unit,
        "evidence": [],
        "missing_reason": "source_missing",
        "normalization_notes": [],
    }


def _payload() -> dict[str, Any]:
    return {
        "period": _present("2026-H1", "/payload/period"),
        "primary_metric": _present(
            "attributable_net_profit", "/payload/primary_metric"
        ),
        "forecast_lower": _present("1000000", "/payload/forecast_lower", unit="CNY_yuan"),
        "forecast_upper": _present("1000000", "/payload/forecast_upper", unit="CNY_yuan"),
        "currency_unit": _present("CNY", "/payload/currency_unit"),
        "yoy_lower": _present("0.10", "/payload/yoy_lower", unit="ratio"),
        "yoy_upper": _present("0.10", "/payload/yoy_upper", unit="ratio"),
        "change_state": _present("increase", "/payload/change_state"),
        "change_reason": _present("主营业务改善", "/payload/change_reason"),
        "accounting_status": _present("unaudited", "/payload/accounting_status"),
        "prior_period_value": _missing(unit="CNY_yuan"),
        "small_base_guard_reason": None,
    }


def _run() -> dict[str, Any]:
    return {
        "run_id": "live-run-1",
        "provider": "deepseek",
        "model_id": "DeepSeek-V3.1-Terminus",
        "tested_at": "2026-08-12T10:00:00+08:00",
        "run_mode": "live",
        "prompt_version": "extract.v1",
        "system_prompt_hash": SHA_A,
        "schema_version": "extraction.v1",
        "schema_hash": SHA_A,
        "rubric_version": "rubric_v1",
        "rubric_hash": SHA_B,
        "dataset_version": "ai-prelabel-v1",
    }


def _analysis(*, predicted_category: str = "earnings_forecast") -> dict[str, Any]:
    return {
        "schema_version": "extraction.v1",
        "analysis_id": "analysis-1",
        "announcement_version_id": "version-1",
        "announcement": {
            "source": "cninfo",
            "source_announcement_id": "announcement-1",
            "source_url": "https://www.cninfo.com.cn/announcement-1",
            "pdf_url": "https://static.cninfo.com.cn/announcement-1.pdf",
            "issuer_name": _present("示例公司", "/announcement/issuer_name"),
            "issuer_code": _present("000001", "/announcement/issuer_code"),
            "title": _present("业绩预告", "/announcement/title"),
            "publish_at": {
                "value_raw": "2026-08-12T09:00:00+08:00",
                "value_normalized": "2026-08-12T09:00:00+08:00",
                "source_record_path": "/announcements/0/publishTime",
                "raw_response_sha256": SHA_A,
            },
            "sign_date": _present("2026-08-11", "/announcement/sign_date"),
            "announcement_number": None,
            "source_query_category": None,
            "content_sha256": SHA_A,
            "revision_group_id": None,
            "revision_relation": "none",
            "supersedes_version_id": None,
            "conflict_flags": [],
        },
        "category_evidence": [_evidence("/predicted_category")],
        "summary_claims": [],
        "validation": {
            "schema_valid": True,
            "business_rules_valid": True,
            "evidence_valid": True,
            "score_coverage": "1",
            "quality_score": "1",
            "score_status": "eligible",
            "error_codes": [],
            "manual_review_reasons": [],
        },
        "extraction_metadata": {
            "provider": "deepseek",
            "model_id": "DeepSeek-V3.1-Terminus",
            "model_snapshot": None,
            "tested_at": "2026-08-12T10:00:00+08:00",
            "temperature": "0",
            "top_p": "1",
            "seed": None,
            "system_prompt_hash": SHA_A,
            "user_prompt_hash": SHA_A,
            "prompt_version": "extract.v1",
            "schema_version": "extraction.v1",
            "input_text_hash": SHA_A,
            "coverage_pages": [1],
            "total_pages": 1,
            "omitted_ranges": [],
            "coverage_reason": "all_pages",
            "raw_model_artifact_ref": "artifact.json",
            "input_tokens": 10,
            "output_tokens": 10,
            "cost": None,
            "latency_ms": 10,
            "call_status": "succeeded",
            "parser_version": "parser.v1",
            "classifier_version": "classifier.v1",
            "run_mode": "live",
        },
        "predicted_category": predicted_category,
        "payload": _payload() if predicted_category == "earnings_forecast" else None,
    }


def _reference_evidence() -> dict[str, Any]:
    return {
        "page": 1,
        "evidence_text": EVIDENCE_TEXT,
        "source_text_hash": SHA_B,
        "locatable": True,
        "sufficient": True,
    }


def _gold(
    *,
    record_id: str = "record-1",
    split: str = "frozen_test",
    issuer_group: str = "issuer-1",
) -> GoldRecord:
    return GoldRecord.model_validate(
        {
            "record_id": record_id,
            "split": split,
            "content_sha256": SHA_A,
            "issuer_group": issuer_group,
            "revision_group": "revision-none",
            "normalized_template_family": "earnings-v1",
            "annotation_status": "ai_prelabel",
            "annotation_version": "ai-prelabel-v1",
            "gold_category": "earnings_forecast",
            "fields": {
                "/payload/forecast_lower": {
                    "value_normalized": "1000000",
                    "unit": "CNY_yuan",
                    "kind": "cny_amount",
                    "applicable": True,
                    "key_field": True,
                    "missing_reason": None,
                    "evidence": [_reference_evidence()],
                },
                "/payload/bonus_per_10": {
                    "value_normalized": None,
                    "unit": "share_per_10",
                    "kind": "shares_per_10",
                    "applicable": False,
                    "key_field": True,
                    "missing_reason": "not_applicable",
                    "evidence": [],
                },
            },
            "claims": [],
        }
    )


def _prediction(
    *, analysis: dict[str, Any] | None = None, record_id: str = "record-1"
) -> PredictionRecord:
    return PredictionRecord.model_validate(
        {
            "record_id": record_id,
            "content_sha256": SHA_A,
            "run": _run(),
            "repair_count": 0,
            "analysis": analysis if analysis is not None else _analysis(),
            "schema_error": None,
        }
    )


def _evaluate(
    gold: GoldRecord, prediction: PredictionRecord
) -> Any:
    return evaluate_quality(
        [gold],
        [prediction],
        require_formal_shape=False,
    )


def test_correct_value_and_reference_evidence_pass_metrics() -> None:
    report = _evaluate(_gold(), _prediction())

    assert report.schema_valid.successes == 1
    assert report.classification_macro_f1 == pytest.approx(0.25)
    assert report.key_fields.micro.model_dump(include={"tp", "fp", "fn"}) == {
        "tp": 1,
        "fp": 9,
        "fn": 0,
    }
    assert report.numeric_accuracy.rate == 1.0
    assert report.evidence_support.successes == 1
    assert report.unsupported_fact_rate.successes == 9
    assert report.scoring_agreement["status"] == "not_evaluated_score_artifact_not_attached"


def test_score_agreement_revalidates_artifact_and_reports_frozen_statistics() -> None:
    gold_data = _gold().model_dump(mode="json")
    gold_data["rubric_components"] = {
        "materiality": 50,
        "certainty": 50,
        "scope": 50,
        "governance_relevance": 50,
    }
    gold_data["direction"] = "uncertain"
    prediction_data = _prediction().model_dump(mode="python")
    prediction_data["score_artifact"] = _score_artifact_data()

    report = _evaluate(
        GoldRecord.model_validate(gold_data),
        PredictionRecord.model_validate(prediction_data),
    )

    agreement = report.scoring_agreement
    assert agreement["status"] == "evaluated"
    assert agreement["component_exact"]["materiality"]["rate"] == 1.0
    assert agreement["component_quadratic_weighted_kappa"]["materiality"] == 1.0
    assert agreement["direction_exact"]["rate"] == 1.0
    assert agreement["importance_spearman_by_class"]["earnings_forecast"] == {
        "n": 1,
        "rho": None,
    }


def test_wrong_value_is_field_fp_and_fn_and_unsupported() -> None:
    analysis = _analysis()
    analysis["payload"]["forecast_lower"]["value_normalized"] = "999900"
    report = _evaluate(_gold(), _prediction(analysis=analysis))

    metric = report.per_field["/payload/forecast_lower"]
    assert (metric.tp, metric.fp, metric.fn) == (0, 1, 1)
    assert report.numeric_accuracy.rate == 0.0
    assert report.unsupported_fact_rate.rate == 0.9


def test_null_is_not_zero_and_unregistered_present_fields_count_fp() -> None:
    analysis = _analysis()
    analysis["payload"]["prior_period_value"] = _present(
        "0", "/payload/prior_period_value", unit="CNY_yuan"
    )
    report = _evaluate(_gold(), _prediction(analysis=analysis))

    assert report.per_field["/payload/bonus_per_10"].fp == 0
    assert report.per_field["/payload/prior_period_value"].fp == 1


def test_abstention_counts_false_negative_and_invalid_schema_is_derived() -> None:
    abstained = _analysis(predicted_category="other")
    report = _evaluate(_gold(), _prediction(analysis=abstained))
    assert report.classification_by_class["earnings_forecast"].fn == 1
    assert report.abstention.rate == 1.0

    invalid = _analysis()
    del invalid["payload"]["forecast_lower"]
    report = _evaluate(_gold(), _prediction(analysis=invalid))
    assert report.schema_valid.successes == 0
    assert report.invalid_record_ids == ("record-1",)


def test_evidence_requires_reference_page_hash_and_text_match() -> None:
    analysis = _analysis()
    analysis["payload"]["forecast_lower"]["evidence"][0]["source_text_hash"] = SHA_A
    report = _evaluate(_gold(), _prediction(analysis=analysis))

    assert report.evidence_support.rate < 1.0
    assert report.unsupported_fact_rate.rate > 0.0


def test_schema_invalid_output_still_counts_present_unsupported_facts() -> None:
    analysis = _analysis()
    analysis["unexpected_top_level"] = "schema drift"
    report = _evaluate(_gold(), _prediction(analysis=analysis))

    assert report.schema_valid.rate == 0.0
    assert report.key_fields.micro.tp == 1
    assert report.unsupported_fact_rate.total == 10


def test_claim_requires_supported_paths_evidence_ids_and_no_benchmark() -> None:
    gold_data = _gold().model_dump(mode="json")
    gold_data["claims"] = [
        {
            "text": "预计净利润为一百万元",
            "supporting_field_paths": ["/payload/forecast_lower"],
            "evidence": [_reference_evidence()],
            "supported": True,
        }
    ]
    analysis = _analysis()
    analysis["summary_claims"] = [
        {
            "claim_id": "claim-1",
            "text": "预计净利润为一百万元",
            "supporting_field_paths": ["/payload/forecast_lower"],
            "evidence_ids": ["ev--payload-forecast_lower"],
            "contains_benchmark_comparison": False,
        }
    ]
    report = _evaluate(GoldRecord.model_validate(gold_data), _prediction(analysis=analysis))
    assert report.unsupported_fact_rate.successes == 9

    analysis["summary_claims"][0]["contains_benchmark_comparison"] = True
    report = _evaluate(GoldRecord.model_validate(gold_data), _prediction(analysis=analysis))
    assert report.unsupported_fact_rate.successes == 10


def test_deterministic_summary_is_supported_by_registered_fact_evidence() -> None:
    analysis = _analysis()
    analysis["summary_claims"] = [
        {
            "claim_id": "claim-1",
            "text": "deterministic fact-bound summary",
            "supporting_field_paths": ["/payload/forecast_lower"],
            "evidence_ids": ["ev--payload-forecast_lower"],
            "contains_benchmark_comparison": False,
        }
    ]

    report = _evaluate(_gold(), _prediction(analysis=analysis))

    # Nine unregistered payload facts remain unsupported; the deterministic
    # fact-bound summary itself introduces no additional unsupported unit.
    assert report.unsupported_fact_rate.successes == 9
    assert report.unsupported_fact_rate.total == 11


def test_different_value_can_still_have_supported_pdf_evidence() -> None:
    gold_data = _gold().model_dump(mode="json")
    gold_data["fields"]["/payload/forecast_lower"]["supported_alternatives"].append(
        _reference_evidence()
    )
    analysis = _analysis()
    analysis["payload"]["forecast_lower"]["value_normalized"] = "999900"
    report = _evaluate(GoldRecord.model_validate(gold_data), _prediction(analysis=analysis))

    metric = report.per_field["/payload/forecast_lower"]
    assert (metric.tp, metric.fp, metric.fn) == (0, 1, 1)
    assert report.evidence_support.successes == 1


def test_free_text_accepts_equivalent_pdf_supported_expression() -> None:
    gold_data = _gold().model_dump(mode="json")
    field = gold_data["fields"]["/payload/forecast_lower"]
    field["kind"] = "string"
    field["unit"] = None
    field["value_normalized"] = "short canonical reference"
    analysis = _analysis()
    analysis["payload"]["forecast_lower"]["unit"] = None
    analysis["payload"]["forecast_lower"]["value_normalized"] = "long equivalent wording"

    report = _evaluate(GoldRecord.model_validate(gold_data), _prediction(analysis=analysis))

    assert report.per_field["/payload/forecast_lower"].tp == 1


def test_decimal_kind_uses_frozen_unit_tolerance() -> None:
    gold_data = _gold().model_dump(mode="json")
    gold_data["fields"]["/payload/forecast_lower"]["kind"] = "decimal"
    analysis = _analysis()
    analysis["payload"]["forecast_lower"]["value_normalized"] = "1000000.50"
    report = _evaluate(GoldRecord.model_validate(gold_data), _prediction(analysis=analysis))

    assert report.per_field["/payload/forecast_lower"].tp == 1
    assert report.numeric_accuracy.rate == 1.0


def test_group_leakage_duplicate_hash_and_split_mismatch_fail_closed() -> None:
    dev = _gold(record_id="dev", split="dev", issuer_group="same")
    frozen_data = _gold(record_id="frozen", issuer_group="same").model_dump(mode="json")
    frozen_data["content_sha256"] = SHA_B
    frozen = GoldRecord.model_validate(frozen_data)
    with pytest.raises(ValueError, match="group leakage"):
        validate_gold_corpus([dev, frozen], require_formal_shape=False)

    issuer_leak_data = frozen.model_dump(mode="json")
    issuer_leak_data["revision_group"] = "different-revision"
    issuer_leak_data["normalized_template_family"] = "different-template"
    with pytest.raises(ValueError, match="issuer leakage"):
        validate_gold_corpus(
            [dev, GoldRecord.model_validate(issuer_leak_data)],
            require_formal_shape=False,
        )

    duplicate_data = _gold(record_id="duplicate").model_dump(mode="json")
    duplicate = GoldRecord.model_validate(duplicate_data)
    with pytest.raises(ValueError, match="duplicate gold content hash"):
        validate_gold_corpus([_gold(), duplicate], require_formal_shape=False)

    wrong_prediction = _prediction(record_id="not-record-1")
    with pytest.raises(ValueError, match="ID mismatch"):
        _evaluate(_gold(), wrong_prediction)


def test_jsonl_loaders_reject_duplicate_keys_and_self_reported_schema_valid(
    tmp_path: Path,
) -> None:
    gold_path = tmp_path / "gold.jsonl"
    gold_path.write_text(
        json.dumps(_gold().model_dump(mode="json"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    assert len(load_gold_jsonl(gold_path, require_formal_shape=False)) == 1

    prediction = _prediction().model_dump(mode="json")
    prediction["schema_valid"] = True
    prediction_path = tmp_path / "prediction.jsonl"
    prediction_path.write_text(json.dumps(prediction) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid prediction row"):
        load_prediction_jsonl(prediction_path)

    duplicate_key_path = tmp_path / "duplicate.jsonl"
    duplicate_key_path.write_text('{"record_id":"a","record_id":"b"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_prediction_jsonl(duplicate_key_path)


def test_prediction_run_metadata_must_match_parsed_analysis() -> None:
    analysis = _analysis()
    analysis["extraction_metadata"]["model_id"] = "different-model"
    with pytest.raises(ValueError, match="metadata mismatch"):
        _evaluate(_gold(), _prediction(analysis=analysis))


def test_replay_cannot_substitute_for_formal_live_quality() -> None:
    prediction_data = _prediction().model_dump(mode="python")
    prediction_data["run"] = deepcopy(prediction_data["run"])
    prediction_data["run"]["run_mode"] = "replay"
    prediction_data["run"]["tested_at"] = datetime(2026, 8, 12, tzinfo=UTC)
    prediction = PredictionRecord.model_validate(prediction_data)
    with pytest.raises(ValueError, match="LIVE run"):
        _evaluate(_gold(), prediction)


def test_semantic_evidence_adjudication_is_exactly_bound_to_span() -> None:
    analysis = _analysis()
    alternate = "另一段原文证据"
    analysis["payload"]["change_reason"] = _present(
        "另一项明确原因",
        "/payload/change_reason",
        evidence_text=alternate,
    )
    prediction = _prediction(analysis=analysis)
    sidecar = EvidenceAdjudicationSet.model_validate(
        {
            "version": "ai-evidence-adjudication-v1",
            "annotator_kind": "AI_semantic_adjudication",
            "split": "frozen_test",
            "run_id": prediction.run.run_id,
            "prediction_sha256": SHA_A,
            "split_sha256": SHA_B,
            "frozen_labels_unchanged": True,
            "protocol": "independent semantic support review",
            "entries": [
                {
                    "record_id": prediction.record_id,
                    "field_path": "/payload/change_reason",
                    "page": 1,
                    "source_text_hash": SHA_B,
                    "evidence_text_sha256": hashlib.sha256(
                        alternate.encode("utf-8")
                    ).hexdigest(),
                    "supported": True,
                    "reason": "the exact source span supports this field",
                }
            ],
        }
    )

    baseline = _evaluate(_gold(), prediction)
    adjudicated = evaluate_quality(
        [_gold()],
        [prediction],
        require_formal_shape=False,
        evidence_adjudication=sidecar,
    )

    assert adjudicated.evidence_support.successes == baseline.evidence_support.successes + 1
    assert adjudicated.evidence_adjudication["supported_entries"] == 1

    changed = analysis.copy()
    changed["payload"] = deepcopy(analysis["payload"])
    changed["payload"]["change_reason"] = _present(
        "另一项明确原因",
        "/payload/change_reason",
        evidence_text=alternate + "篡改",
    )
    changed_report = evaluate_quality(
        [_gold()],
        [_prediction(analysis=changed)],
        require_formal_shape=False,
        evidence_adjudication=sidecar,
    )
    assert changed_report.evidence_support.successes == baseline.evidence_support.successes


def test_formal_shape_requires_exactly_forty_rows() -> None:
    with pytest.raises(ValueError, match="requires 40"):
        validate_gold_corpus([_gold()], require_formal_shape=True)


def test_rubric_components_are_discrete_and_complete() -> None:
    value = _gold().model_dump(mode="json")
    value["rubric_components"] = {
        "materiality": 50,
        "certainty": 75,
        "scope": 50,
        "governance_relevance": 25,
    }
    value["direction"] = "positive"
    assert GoldRecord.model_validate(value).rubric_components["certainty"] == 75

    value["rubric_components"]["certainty"] = 60
    with pytest.raises(ValueError, match="discrete anchors"):
        GoldRecord.model_validate(value)
