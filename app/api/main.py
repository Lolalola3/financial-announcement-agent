"""Thin localhost API: query surfaces only; no synchronous long-running work."""

from __future__ import annotations

from typing import Any

try:
    from fastapi import FastAPI, HTTPException
except ImportError as exc:  # pragma: no cover - exercised only without the optional extra
    raise RuntimeError(
        "FastAPI is optional; install with `uv sync --extra api` before importing app.api.main"
    ) from exc
from sqlalchemy import select

from app.config import AppSettings
from app.doctor import run_doctor
from app.storage.db import build_engine, upgrade_database
from app.storage.models import AnalysisRun
from app.storage.repository import Repository


def create_app(settings: AppSettings | None = None) -> FastAPI:
    settings = settings or AppSettings.from_environment()
    api = FastAPI(title="Financial Announcement Agent", version="0.1.0")

    @api.get("/health")
    def health() -> dict[str, Any]:
        report = run_doctor(settings)
        return {"core_ok": report.core_ok, "mode": "localhost_single_writer"}

    @api.get("/announcements")
    def announcements() -> list[dict[str, Any]]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            return Repository(engine).list_results()
        finally:
            engine.dispose()

    @api.get("/runs/{run_id}")
    def run_status(run_id: str) -> dict[str, Any]:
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
            return dict(row)
        finally:
            engine.dispose()

    @api.get("/reviews")
    def reviews() -> list[dict[str, Any]]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            rows = Repository(engine).open_reviews()
            return [
                {
                    "review_id": row["review_id"],
                    "extraction_id": row["extraction_id"],
                    "reasons_json": row["reasons_json"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        finally:
            engine.dispose()

    return api


app = create_app()
