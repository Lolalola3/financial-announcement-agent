"""UTC clock seam used by persistence and tests."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)
