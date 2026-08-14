from __future__ import annotations

from app.adapters.sources.cninfo import CNINFO_SOURCE_CONTRACT
from app.config import PROJECT_ROOT
from app.live_reports import load_valid_cninfo_report


def test_cninfo_live_contract_has_a_dated_verification_record() -> None:
    assert CNINFO_SOURCE_CONTRACT["verification_status"] == "live_smoke_verified"
    assert CNINFO_SOURCE_CONTRACT["tested_at"]
    report = load_valid_cninfo_report(
        PROJECT_ROOT / "evals" / "reports" / "cninfo-live-engineering-summary.json"
    )
    assert report is not None
    assert report["live_pagination_scope"].startswith("three-market first-page")
