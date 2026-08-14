"""Thin localhost API: typed, read-only query surfaces and no long-running jobs."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

try:
    from fastapi import FastAPI, HTTPException, Query
    from fastapi import Path as PathParameter
except ImportError as exc:  # pragma: no cover - only without the optional extra
    raise RuntimeError(
        "FastAPI is optional; install with `uv sync --extra api` before importing app.api.main"
    ) from exc

from app.api.read import (
    list_announcements,
    list_reviews,
    list_runs,
    load_announcement_detail,
    load_page_text,
    load_run,
    model_call_stats,
)
from app.api.schemas import (
    AnnouncementDetail,
    AnnouncementPage,
    AnnouncementSummary,
    FactAnswerView,
    HealthResponse,
    ModelCallStats,
    PageTextView,
    QAResponse,
    ReviewSummary,
    RunStatusResponse,
    RunSummary,
    SearchHitResponse,
    SearchResponse,
)
from app.config import AppSettings
from app.doctor import run_doctor
from app.storage.db import build_engine, upgrade_database


def _read_connection(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def _retrieval_error(query: str, *, hybrid: bool, code: str) -> SearchResponse:
    return SearchResponse(
        mode="hybrid" if hybrid else "fts",
        query=query,
        hits=(),
        index_available=False,
        refused=True,
        refusal_code=code,
    )


def create_app(settings: AppSettings | None = None) -> FastAPI:
    settings = settings or AppSettings.from_environment()
    api = FastAPI(
        title="Financial Announcement Agent",
        version="0.2.0",
        description=(
            "Local read-only query API. Fetch, parse, extraction, review import, index rebuild, "
            "and evaluation remain explicit CLI workflows."
        ),
    )

    @api.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(core_ok=run_doctor(settings).core_ok)

    @api.get("/announcements", response_model=AnnouncementPage, tags=["results"])
    def announcements(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        source: str | None = Query(default=None, min_length=1, max_length=32),
        category: str | None = Query(default=None, min_length=1, max_length=64),
        issuer_code: str | None = Query(default=None, min_length=1, max_length=16),
        score_status: str | None = Query(default=None, min_length=1, max_length=32),
        query: str | None = Query(default=None, min_length=1, max_length=100),
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> AnnouncementPage:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            total, rows = list_announcements(
                engine,
                source=source,
                category=category,
                issuer_code=issuer_code,
                score_status=score_status,
                query=query,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
                offset=offset,
            )
            return AnnouncementPage(
                total=total,
                items=tuple(AnnouncementSummary.model_validate(row) for row in rows),
            )
        finally:
            engine.dispose()

    @api.get(
        "/announcements/{analysis_id}",
        response_model=AnnouncementDetail,
        tags=["results"],
    )
    def announcement_detail(analysis_id: str) -> AnnouncementDetail:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            row = load_announcement_detail(engine, analysis_id)
            if row is None:
                raise HTTPException(status_code=404, detail="analysis not found")
            return AnnouncementDetail.model_validate(row)
        finally:
            engine.dispose()

    @api.get(
        "/pages/{version_id}/{page_number}",
        response_model=PageTextView,
        tags=["results"],
    )
    def page_text(
        version_id: str,
        page_number: int = PathParameter(ge=1),
    ) -> PageTextView:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            row = load_page_text(engine, version_id, page_number)
            if row is None:
                raise HTTPException(status_code=404, detail="page not found")
            return PageTextView.model_validate(row)
        finally:
            engine.dispose()

    @api.get("/runs", response_model=list[RunSummary], tags=["runs"])
    def runs(
        status: str | None = Query(default=None, min_length=1, max_length=32),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[RunSummary]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            return [
                RunSummary.model_validate(row)
                for row in list_runs(engine, status=status, limit=limit)
            ]
        finally:
            engine.dispose()

    @api.get("/runs/{run_id}", response_model=RunStatusResponse, tags=["runs"])
    def run_status(run_id: str) -> RunStatusResponse:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            row = load_run(engine, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail="run not found")
            return RunStatusResponse.model_validate(row)
        finally:
            engine.dispose()

    @api.get("/model-stats", response_model=ModelCallStats, tags=["runs"])
    def model_stats() -> ModelCallStats:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            return ModelCallStats.model_validate(model_call_stats(engine))
        finally:
            engine.dispose()

    @api.get("/reviews", response_model=list[ReviewSummary], tags=["reviews"])
    def reviews(
        status: str = Query(default="open", min_length=1, max_length=32),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[ReviewSummary]:
        upgrade_database(settings.storage.database_path)
        engine = build_engine(settings.storage.database_path)
        try:
            return [
                ReviewSummary.model_validate(row)
                for row in list_reviews(engine, status=status, limit=limit)
            ]
        finally:
            engine.dispose()

    @api.get("/retrieval/search", response_model=SearchResponse, tags=["retrieval"])
    def retrieval_search(
        query: str = Query(min_length=1, max_length=500),
        limit: int = Query(default=5, ge=1, le=20),
        category: str | None = Query(default=None, min_length=1, max_length=64),
        issuer_code: str | None = Query(default=None, min_length=1, max_length=16),
        include_history: bool = Query(default=False),
        hybrid: bool = Query(default=False),
    ) -> SearchResponse:
        from app.extras.embeddings import SentenceTransformerEmbeddingProvider
        from app.extras.retrieval import search

        filters = {
            key: value
            for key, value in {"category": category, "issuer_code": issuer_code}.items()
            if value is not None
        }
        try:
            with _read_connection(settings.storage.retrieval_database) as connection:
                hits = search(
                    connection,
                    query,
                    limit=limit,
                    filters=filters,
                    include_history=include_history,
                    strategy="hybrid" if hybrid else "lexical",
                    embedding_provider=(
                        SentenceTransformerEmbeddingProvider() if hybrid else None
                    ),
                )
        except (FileNotFoundError, RuntimeError):
            return _retrieval_error(query, hybrid=hybrid, code="index_or_model_unavailable")
        return SearchResponse(
            mode="hybrid" if hybrid else "fts",
            query=query,
            hits=tuple(
                SearchHitResponse(
                    source=hit.source,
                    source_id=hit.source_id,
                    version_id=hit.version_id,
                    page_number=hit.page_number,
                    snippet=hit.snippet,
                    citation=hit.citation,
                    rank=hit.rank,
                    issuer_code=hit.issuer_code,
                    category=hit.category,
                    published_at=hit.published_at,
                    revision_relation=hit.revision_relation,
                    hybrid_score=hit.fusion_score,
                    bm25_rank=hit.lexical_rank,
                    vector_rank=hit.dense_rank,
                    lexical_score=hit.lexical_score,
                    dense_score=hit.dense_score,
                )
                for hit in hits
            ),
            index_available=True,
        )

    @api.get("/retrieval/ask", response_model=QAResponse, tags=["retrieval"])
    def retrieval_ask(
        question: str = Query(min_length=1, max_length=500),
        limit: int = Query(default=5, ge=1, le=12),
        category: str | None = Query(default=None, min_length=1, max_length=64),
        issuer_code: str | None = Query(default=None, min_length=1, max_length=16),
        include_history: bool = Query(default=False),
        hybrid: bool = Query(default=True),
    ) -> QAResponse:
        from app.extras.embeddings import SentenceTransformerEmbeddingProvider
        from app.extras.retrieval import answer_question

        filters = {
            key: value
            for key, value in {"category": category, "issuer_code": issuer_code}.items()
            if value is not None
        }
        try:
            with _read_connection(settings.storage.retrieval_database) as connection:
                result = answer_question(
                    connection,
                    question,
                    filters=filters,
                    limit=limit,
                    citation_limit=1,
                    include_history=include_history,
                    strategy=cast(
                        Literal["lexical", "hybrid"],
                        "hybrid" if hybrid else "lexical",
                    ),
                    embedding_provider=(
                        SentenceTransformerEmbeddingProvider() if hybrid else None
                    ),
                )
        except (FileNotFoundError, RuntimeError):
            return QAResponse(
                mode="hybrid" if hybrid else "fts",
                question=question,
                answer="检索索引或可选向量模型不可用。",
                facts=(),
                refused=True,
                refusal_code="index_or_model_unavailable",
                index_available=False,
            )
        return QAResponse(
            mode="hybrid" if hybrid else "fts",
            question=question,
            answer=result.answer,
            facts=tuple(
                FactAnswerView(
                    statement=fact.statement,
                    snippet=fact.snippet,
                    citations=fact.citations,
                    supported=fact.supported,
                    refusal_code=fact.refusal_code,
                )
                for fact in result.facts
            ),
            refused=result.refused,
            refusal_code=result.refusal_code,
        )

    return api


app = create_app()
