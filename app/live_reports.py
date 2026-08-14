"""Validation for tracked, secret-free LIVE engineering evidence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CNINFO_REPORT_VERSION = "cninfo_live_engineering_summary_v1"


def load_valid_cninfo_report(path: Path) -> dict[str, Any] | None:
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    hashes = value.get("evidence_hashes")
    coverage = value.get("pipeline_coverage")
    matches = value.get("independent_category_matches")
    if not isinstance(hashes, dict) or not all(
        isinstance(item, str)
        and len(item) == 64
        and all(character in "0123456789abcdef" for character in item)
        for item in hashes.values()
    ):
        return None
    if not isinstance(coverage, dict) or any(
        coverage.get(key) != 65
        for key in (
            "pdf_cas",
            "announcement_versions",
            "documents",
        )
    ):
        return None
    if not isinstance(matches, dict) or matches.get("total") != sum(
        matches.get(key, -1000)
        for key in (
            "earnings_forecast",
            "major_contract",
            "dividend_distribution",
            "ownership_change",
        )
    ):
        return None
    if (
        value.get("report_version") != CNINFO_REPORT_VERSION
        or value.get("status") != "engineering_sample_verified"
        or value.get("source") != "cninfo"
        or value.get("source_contract_version") != "source_contract_v1"
        or value.get("combined_unique_candidates") != 65
        or value.get("gold_status") != "not_gold"
        or value.get("secrets_recorded") is not False
        or value.get("cookies_recorded") is not False
        or value.get("announcement_text_recorded") is not False
        or value.get("commercial_authorization") is not False
        or not isinstance(value.get("tested_at"), str)
    ):
        return None
    return value
