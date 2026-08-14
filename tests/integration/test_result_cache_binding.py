from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from app.config import AppSettings, StorageSettings
from app.demo import run_offline_demo
from app.storage.db import build_engine
from app.storage.repository import Repository


def test_cache_key_returns_the_analysis_from_its_own_run(tmp_path: Path) -> None:
    settings = AppSettings(
        storage=StorageSettings(
            data_dir=tmp_path,
            database_path=tmp_path / "cache-binding.db",
            raw_dir=tmp_path / "raw",
            cas_dir=tmp_path / "cas",
            review_dir=tmp_path / "review",
        )
    )
    run_offline_demo(settings, reset=True, case_ids={"offline-earnings-001"})
    engine = build_engine(settings.storage.database_path)
    try:
        with engine.connect() as connection:
            rows = (
                connection.execute(
                    text(
                        """
                    SELECT e.id AS extraction_id, e.run_id, e.announcement_version_id,
                           s.input_hash AS cache_key
                    FROM extraction e
                    JOIN stage_event s
                      ON s.run_id = e.run_id
                     AND s.announcement_version_id = e.announcement_version_id
                     AND s.stage = 'completed'
                    """
                    )
                )
                .mappings()
                .all()
            )
        assert len(rows) == 1
        old = rows[0]

        run_offline_demo(settings, reset=False, case_ids={"offline-earnings-001"})
        # Remove only the stage claim so a new extraction is generated for the same
        # immutable input, then restore the old claim to exercise old→new→old.
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM stage_event WHERE stage='completed' AND input_hash=:key"),
                {"key": old["cache_key"]},
            )
        run_offline_demo(settings, reset=False, case_ids={"offline-earnings-001"})
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE stage_event
                       SET input_hash=:old_key, run_id=:old_run
                     WHERE stage='completed'
                       AND announcement_version_id=:version_id
                    """
                ),
                {
                    "old_key": old["cache_key"],
                    "old_run": old["run_id"],
                    "version_id": old["announcement_version_id"],
                },
            )
        result = Repository(engine).get_result(
            str(old["announcement_version_id"]), cache_key=str(old["cache_key"])
        )
        assert result is not None
        assert result.analysis.analysis_id == old["extraction_id"]
    finally:
        engine.dispose()
