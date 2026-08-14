"""CAS lease claim/recovery for the deterministic SQLite state machine."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import Engine, and_, or_, select, update

from app.storage.models import StageEvent


def claim_stage(
    engine: Engine,
    *,
    stage_event_id: str,
    owner: str,
    now: datetime,
    lease_seconds: int = 60,
) -> bool:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    with engine.begin() as connection:
        result = connection.execute(
            update(StageEvent)
            .where(
                StageEvent.id == stage_event_id,
                or_(
                    StageEvent.status.in_(("pending", "retryable_failed")),
                    and_(
                        StageEvent.status == "running",
                        StageEvent.lease_expires_at.is_not(None),
                        StageEvent.lease_expires_at < now,
                    ),
                ),
            )
            .values(
                status="running",
                owner=owner,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                attempt=StageEvent.attempt + 1,
                updated_at=now,
            )
        )
        return result.rowcount == 1


def heartbeat_stage(
    engine: Engine,
    *,
    stage_event_id: str,
    owner: str,
    now: datetime,
    lease_seconds: int = 60,
) -> bool:
    with engine.begin() as connection:
        result = connection.execute(
            update(StageEvent)
            .where(
                StageEvent.id == stage_event_id,
                StageEvent.status == "running",
                StageEvent.owner == owner,
                StageEvent.lease_expires_at >= now,
            )
            .values(
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
        )
        return result.rowcount == 1


def stage_owner(engine: Engine, stage_event_id: str) -> str | None:
    with engine.connect() as connection:
        return connection.execute(
            select(StageEvent.owner).where(StageEvent.id == stage_event_id)
        ).scalar_one_or_none()
