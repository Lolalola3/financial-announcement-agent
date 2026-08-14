"""Thin localhost API: typed query surfaces only; no synchronous long-running work."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

try:
    from fastapi import FastAPI, HTTPException, Query
except ImportError as exc:  # pragma: no cover - exercised only without the optional extra
    raise RuntimeError(
        "FastAPI is optional; install with `uv sync --extra api` before importing app.api.main"
    ) from exc
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.config import AppSettings
from app.doctor import run_doctor
from app.storage.db import build_engine, upgrade_database
from app.storage.models import AnalysisRun
from app.storage.repository import Repository


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    core_ok: bool
    mode: Literal["localhost_single_writer"] = "localhost_single_writer"
    api_version: Literal["v1"] = "v1"


class AnnouncementSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    source_announcement_id: str
    version_id: str
    analysis_id: str
    category: str
    score_status: str
    importance: str | None = None


class RunStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    mode: str
    status: str
    started_at: datetime
    completed_at: datetime | None = None


class ReviewSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    review_id: str
    extraction_id: str
    reasons: tuple[str, ...]
    created_at: datetime


def _review_reasons(serialized: object) -> tuple[str, ...]:
    try:
        value: object = json.loads(str(serialized))
    except json.JSONDecodeError:
        return ("review reason metadata is invalid",)
    if not isinstance(value, list):
        return ("review reason metadata is invalid",)
    return tuple(str(item) for item in value)


def create_app(settings: AppSettings | None = None) -> FastAPI:
    settings = settings or AppSettings.from_environment()
    api = FastAPI(
        title="Financial Announcement Agent",
        version="0.1.0",
        description=(
            "Local read-only query API. Long-running fetch, parse, extraction, review import, "
            "and evaluation remain explicit CLI workflows."
        ),
    )

    @api.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        report = run_doctor(settings)
        return HealthResponse(core_ok=report.core_ok)

    @api.get(
        "/announcements",
        response_model=list[AnnouncementSummary],
        tags=["results"],
    )
    def announcements(
        limit: int = Query(default=50, ge=1, le=200),
        source: str | None = Query(default=None, min_length=1, max_length=32),
        category: str | None = Query(default=None, min_length=1, max_length=64),
    ) -> list[AnnouncementSummary]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            rows = Repository(engine).list_results()
            selected = (
                row
                for row in rows
                if (source is None or str(row["source"]) == source)
                and (category is None or str(row["category"]) == category)
            )
            return [AnnouncementSummary.model_validate(row) for row in selected][:limit]
        finally:
            engine.dispose()

    @api.get("/runs/{run_id}", response_model=RunStatusResponse, tags=["runs"])
    def run_status(run_id: str) -> RunStatusResponse:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            with engine.connect() as connection:
                row = (
                    connection.execute(
                        select(
                            AnalysisRun.id,
                            AnalysisRun.mode,
                            AnalysisRun.status,
                            AnalysisRun.started_at,
                            AnalysisRun.completed_at,
                        ).where(AnalysisRun.id == run_id)
                    )
                    .mappings()
                    .first()
                )
            if row is None:
                raise HTTPException(status_code=404, detail="run not found")
            return RunStatusResponse.model_validate(dict(row))
        finally:
            engine.dispose()

    @api.get("/reviews", response_model=list[ReviewSummary], tags=["reviews"])
    def reviews(limit: int = Query(default=50, ge=1, le=200)) -> list[ReviewSummary]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            rows = Repository(engine).open_reviews()
            return [
                ReviewSummary(
                    review_id=str(row["review_id"]),
                    extraction_id=str(row["extraction_id"]),
                    reasons=_review_reasons(row["reasons_json"]),
                    created_at=row["created_at"],
                )
                for row in rows[:limit]
            ]
        finally:
            engine.dispose()

    return api


app = create_app()
