"""Replay engineering evaluation and Wilson intervals."""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from app.config import AppSettings
from app.demo import SYNTHETIC_CASES, run_offline_demo


def wilson_interval(
    successes: int, total: int, z: float = 1.959963984540054
) -> tuple[float, float]:
    if total < 0 or successes < 0 or successes > total:
        raise ValueError("invalid binomial counts")
    if total == 0:
        return (0.0, 0.0)
    proportion = successes / total
    denominator = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / denominator
    margin = (
        z
        * math.sqrt(proportion * (1 - proportion) / total + z * z / (4 * total * total))
        / denominator
    )
    return (max(0.0, center - margin), min(1.0, center + margin))


def evaluate_synthetic_coverage(
    output: Path,
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    """Run 100 deterministic engineering records (25 replicas per synthetic type)."""

    settings = settings or AppSettings.from_environment()
    result = run_offline_demo(settings)
    base_results = {item["category"]: item for item in result["results"]}
    records: list[dict[str, Any]] = []
    for case in SYNTHETIC_CASES:
        category = str(case["category"])
        for replica in range(25):
            records.append(
                {
                    "engineering_id": f"{case['id']}-replica-{replica + 1:02d}",
                    "category": category,
                    "eligible": True,
                    "completed": base_results[category]["status"] == "eligible",
                    "mode": "replay",
                    "synthetic": True,
                }
            )
    counts: Counter[str] = Counter()
    counts["discovered"] = len(records)
    counts["download_attempted"] = len(records)
    counts["downloaded"] = len(records)
    counts["eligible"] = sum(item["eligible"] for item in records)
    counts["completed"] = sum(item["completed"] for item in records)
    counts["manual_review"] = 0
    counts["insufficient_data"] = 0
    counts["terminal_failed"] = 0
    low, high = wilson_interval(counts["completed"], counts["eligible"])
    report: dict[str, Any] = {
        "report_version": "evaluation_report_v1",
        "mode": "REPLAY",
        "corpus": "synthetic_engineering_100",
        "warning": (
            "Replicated synthetic fixtures validate orchestration only; "
            "they are not CNINFO coverage, "
            "human gold, natural holdout, or LIVE model quality evidence."
        ),
        "funnel": dict(counts),
        "offline_eligible_e2e": {
            "successes": counts["completed"],
            "total": counts["eligible"],
            "rate": counts["completed"] / counts["eligible"],
            "wilson_95": [low, high],
        },
        "live_model_gates": {
            "status": "blocked_no_validated_exact_model_contract",
            "schema_valid": None,
            "classification_macro_f1": None,
            "field_precision": None,
            "field_recall": None,
            "evidence_support": None,
        },
        "records": records,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
