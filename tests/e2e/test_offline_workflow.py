from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from typer.testing import CliRunner

from app.cli import app
from app.storage.db import build_engine
from app.storage.models import StageEvent

runner = CliRunner()


def _set_data_dir(monkeypatch: object, tmp_path: Path) -> None:
    monkeypatch.setenv("ANNOUNCEMENT_AGENT_DATA_DIR", str(tmp_path))


def test_single_batch_resume_and_export_are_offline_and_idempotent(
    tmp_path: Path, monkeypatch: object
) -> None:
    _set_data_dir(monkeypatch, tmp_path)
    single = runner.invoke(app, ["process", "offline-earnings-001", "--offline"])
    assert single.exit_code == 0, single.output
    assert json.loads(single.stdout)["replay_fixture_reads"] == 1

    batch = runner.invoke(app, ["run", "--offline"])
    assert batch.exit_code == 0, batch.output
    batch_result = json.loads(batch.stdout)
    assert batch_result["processed"] == 4
    assert batch_result["replay_fixture_reads"] == 3

    resumed = runner.invoke(app, ["resume", "--offline"])
    assert resumed.exit_code == 0, resumed.output
    resume_result = json.loads(resumed.stdout)
    assert resume_result["replay_fixture_reads"] == 0
    assert all(item["cache_hit"] for item in resume_result["results"])
    engine = build_engine(tmp_path / "announcement_agent.db")
    try:
        with engine.connect() as connection:
            stages = set(connection.execute(select(StageEvent.stage)).scalars())
        assert {
            "downloaded",
            "text_extracted",
            "classified",
            "structured",
            "validated",
            "scored",
            "completed",
        } <= stages
    finally:
        engine.dispose()

    output = tmp_path / "exports" / "results.json"
    exported = runner.invoke(app, ["export", str(output)])
    assert exported.exit_code == 0, exported.output
    rows = json.loads(output.read_text(encoding="utf-8"))
    assert {row["category"] for row in rows} == {
        "earnings_forecast",
        "major_contract",
        "dividend_distribution",
        "ownership_change",
    }


def test_live_path_is_blocked_by_default(tmp_path: Path, monkeypatch: object) -> None:
    _set_data_dir(monkeypatch, tmp_path)
    result = runner.invoke(app, ["process", "offline-earnings-001"])
    assert result.exit_code == 2

    fetch = runner.invoke(
        app,
        ["fetch", "--start-date", "2026-01-01", "--end-date", "2026-01-02"],
    )
    assert fetch.exit_code == 2
    assert "requires explicit --live" in fetch.output
    sse = runner.invoke(
        app,
        [
            "fetch-sse",
            "--start-date",
            "2026-01-01",
            "--end-date",
            "2026-01-02",
            "--metadata-only",
        ],
    )
    assert sse.exit_code == 2
    assert "requires explicit --live" in sse.output
    assert "LIVE processing is blocked" in result.output

    live_pipeline = runner.invoke(app, ["process-live"])
    assert live_pipeline.exit_code == 2
    assert "requires explicit --live" in live_pipeline.output

    full_contract = runner.invoke(app, ["llm-contract-full"])
    assert full_contract.exit_code == 2
    assert "requires explicit --live" in full_contract.output
