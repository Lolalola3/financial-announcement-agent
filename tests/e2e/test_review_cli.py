from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import insert, select
from typer.testing import CliRunner

from app.cli import app
from app.storage.db import build_engine
from app.storage.models import AnalysisRun, Extraction, Review

runner = CliRunner()


def test_review_export_and_import_cli_creates_new_version(
    tmp_path: Path, monkeypatch: object
) -> None:
    monkeypatch.setenv("ANNOUNCEMENT_AGENT_DATA_DIR", str(tmp_path))
    processed = runner.invoke(app, ["process", "offline-earnings-001", "--offline"])
    assert processed.exit_code == 0, processed.output
    database = tmp_path / "announcement_agent.db"
    engine = build_engine(database)
    try:
        with engine.begin() as connection:
            extraction_id = connection.execute(select(Extraction.id)).scalar_one()
            created_at = connection.execute(select(AnalysisRun.started_at)).scalar_one()
            connection.execute(
                insert(Review).values(
                    id="review-cli",
                    extraction_id=extraction_id,
                    status="open",
                    reasons_json='["cli review"]',
                    bundle_hash="b" * 64,
                    imported_extraction_id=None,
                    created_at=created_at,
                    resolved_at=None,
                )
            )
    finally:
        engine.dispose()

    bundle = tmp_path / "review" / "bundle.json"
    exported = runner.invoke(app, ["review-export", str(bundle)])
    assert exported.exit_code == 0, exported.output
    payload = json.loads(bundle.read_text(encoding="utf-8"))
    payload[0]["corrected_analysis"]["payload"]["change_reason"]["normalization_notes"] = [
        "reviewed via CLI"
    ]
    bundle.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    imported = runner.invoke(app, ["review-import", str(bundle)])
    assert imported.exit_code == 0, imported.output
    assert json.loads(imported.stdout)["imported"] == 1
