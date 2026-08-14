from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import func, select

from app.config import AppSettings, StorageSettings
from app.demo import run_offline_demo
from app.review import export_reviews, import_reviews
from app.storage.db import build_engine, upgrade_database
from app.storage.models import AnalysisRun, Extraction, Review


def _settings(tmp_path: Path) -> AppSettings:
    return AppSettings(
        storage=StorageSettings(
            data_dir=tmp_path,
            database_path=tmp_path / "agent.db",
            raw_dir=tmp_path / "raw",
            cas_dir=tmp_path / "cas",
            review_dir=tmp_path / "review",
        )
    )


def test_review_import_creates_new_analysis_and_preserves_original(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    run_offline_demo(settings, reset=True, case_ids={"offline-earnings-001"})
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    try:
        with engine.begin() as connection:
            extraction_id = connection.execute(select(Extraction.id)).scalar_one()
            connection.execute(
                Review.__table__.insert().values(
                    id="review-1",
                    extraction_id=extraction_id,
                    status="open",
                    reasons_json='["manual correction requested"]',
                    bundle_hash="a" * 64,
                    imported_extraction_id=None,
                    created_at=connection.execute(
                        select(AnalysisRun.started_at).limit(1)
                    ).scalar_one(),
                    resolved_at=None,
                )
            )
    finally:
        engine.dispose()

    bundle_path = tmp_path / "review.json"
    assert export_reviews(bundle_path, settings) == 1
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    bundle[0]["corrected_analysis"]["payload"]["change_reason"]["normalization_notes"] = [
        "human reviewed"
    ]
    bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    assert import_reviews(bundle_path, settings) == 1

    engine = build_engine(settings.storage.database_path)
    try:
        with engine.connect() as connection:
            assert connection.execute(select(func.count(Extraction.id))).scalar_one() == 2
            review = connection.execute(select(Review)).mappings().one()
            assert review["status"] == "resolved"
            assert review["imported_extraction_id"] != extraction_id
    finally:
        engine.dispose()
