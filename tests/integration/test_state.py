from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import insert, select

from app.pipeline.state import claim_stage, heartbeat_stage, stage_owner
from app.storage.db import build_engine, upgrade_database
from app.storage.models import AnalysisRun, Announcement, AnnouncementVersion, Artifact, StageEvent


def test_expired_lease_is_reclaimed_but_live_lease_is_not(tmp_path: Path) -> None:
    database = tmp_path / "state.db"
    upgrade_database(database)
    engine = build_engine(database)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with engine.begin() as connection:
        connection.execute(
            insert(Announcement).values(
                id="a",
                source="offline_fixture",
                source_announcement_id="1",
                issuer_code="000001",
                latest_version_id=None,
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            insert(Artifact).values(
                id="artifact",
                kind="pdf",
                sha256="a" * 64,
                relative_path="fixture.pdf",
                byte_size=1,
                mime_type="application/pdf",
                created_at=now,
            )
        )
        connection.execute(
            insert(AnnouncementVersion).values(
                id="v",
                announcement_id="a",
                content_sha256="a" * 64,
                pdf_artifact_id="artifact",
                source_url="https://offline.invalid/1",
                pdf_url="https://offline.invalid/1.pdf",
                revision_relation="none",
                created_at=now,
            )
        )
        connection.execute(
            insert(AnalysisRun).values(
                id="run",
                trace_id="trace",
                mode="replay",
                status="running",
                config_hash="b" * 64,
                started_at=now,
            )
        )
        connection.execute(
            insert(StageEvent).values(
                id="stage",
                run_id="run",
                trace_id="trace",
                announcement_version_id="v",
                stage="extract",
                status="running",
                attempt=1,
                owner="dead-worker",
                lease_expires_at=now - timedelta(seconds=1),
                input_hash="c" * 64,
                stage_version="extract.v1",
                created_at=now,
                updated_at=now,
            )
        )
    assert claim_stage(engine, stage_event_id="stage", owner="new-worker", now=now)
    assert stage_owner(engine, "stage") == "new-worker"
    assert not claim_stage(engine, stage_event_id="stage", owner="other", now=now)
    assert heartbeat_stage(engine, stage_event_id="stage", owner="new-worker", now=now)
    with engine.connect() as connection:
        attempt = connection.execute(
            select(StageEvent.attempt).where(StageEvent.id == "stage")
        ).scalar_one()
    assert attempt == 2
    engine.dispose()
