from __future__ import annotations

import json
from pathlib import Path

from app.config import PROJECT_ROOT
from app.live_reports import load_valid_cninfo_report


def test_cninfo_report_rejects_tampered_coverage(tmp_path: Path) -> None:
    source = PROJECT_ROOT / "evals" / "reports" / "cninfo-live-engineering-summary.json"
    value = json.loads(source.read_text(encoding="utf-8"))
    assert load_valid_cninfo_report(source) == value

    value["pipeline_coverage"]["pdf_cas"] = 64
    tampered = tmp_path / "cninfo.json"
    tampered.write_text(json.dumps(value), encoding="utf-8")
    assert load_valid_cninfo_report(tampered) is None
