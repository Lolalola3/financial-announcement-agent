from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from app.storage.db import build_engine, upgrade_database
from app.storage.repository import Repository

CORE_TABLES = {
    "alembic_version",
    "announcement",
    "announcement_version",
    "source_fetch",
    "artifact",
    "document",
    "page",
    "analysis_run",
    "stage_event",
    "extraction",
    "evidence",
    "score",
    "versioned_asset",
    "review",
    "chunk_generation",
    "generation_extraction_link",
    "provider_call",
    "rubric_proposal",
}


def test_empty_sqlite_database_migrates_to_head_idempotently(tmp_path: Path) -> None:
    database_path = tmp_path / "nested" / "phase1.sqlite3"
    assert not database_path.exists()

    upgrade_database(database_path)
    upgrade_database(database_path)

    assert database_path.is_file()
    engine = build_engine(database_path)
    try:
        assert set(inspect(engine).get_table_names()) >= CORE_TABLES
        with engine.connect() as connection:
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            foreign_keys = connection.execute(text("PRAGMA foreign_keys")).scalar_one()
            journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar_one()
            busy_timeout = connection.execute(text("PRAGMA busy_timeout")).scalar_one()
    finally:
        engine.dispose()

    assert revision == "0004_experiment_execution"
    assert foreign_keys == 1
    assert str(journal_mode).lower() == "wal"
    assert busy_timeout >= 5000


def test_latest_pdf_registration_returns_none_without_ambiguous_join(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "latest.sqlite3"
    upgrade_database(database_path)
    engine = build_engine(database_path)
    try:
        assert Repository(engine).latest_pdf_registration("cninfo", "missing") is None
    finally:
        engine.dispose()
