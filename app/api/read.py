"""Read-only SQLAlchemy query helpers behind the demo API.

Everything here runs against the local Core database in short read transactions.
No route ever mutates state, downloads, or calls a model.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, case, func, select

from app.storage.models import (
    AnalysisRun,
    Announcement,
    AnnouncementVersion,
    ChunkGeneration,
    Document,
    EvidenceRecord,
    Extraction,
    Page,
    ProviderCall,
    Review,
    ScoreRecord,
    StageEvent,
)

_FAILED_STAGE_STATUSES = frozenset({"retryable_failed", "terminal_failed", "failed"})

_MODEL_METADATA_KEYS = frozenset(
    {
        "provider",
        "model_id",
        "run_mode",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "call_status",
        "coverage_pages",
        "total_pages",
        "omitted_ranges",
        "coverage_reason",
        "temperature",
        "top_p",
        "schema_version",
    }
)


def _json_object(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _payload_title(payload_json: str) -> str | None:
    payload = _json_object(payload_json)
    announcement = payload.get("announcement")
    if not isinstance(announcement, dict):
        return None
    title = announcement.get("title")
    if not isinstance(title, dict):
        return None
    normalized = title.get("value_normalized")
    return str(normalized) if normalized is not None else None


def _score_extras(artifact_json: str) -> dict[str, Any]:
    artifact = _json_object(artifact_json)
    direction = artifact.get("direction_decision")
    direction_value = direction.get("direction") if isinstance(direction, dict) else None
    return {
        "quality_score": artifact.get("final_quality_score"),
        "direction": direction_value,
        "impact_strength": artifact.get("impact_strength"),
    }


def list_announcements(
    engine: Engine,
    *,
    source: str | None = None,
    category: str | None = None,
    issuer_code: str | None = None,
    score_status: str | None = None,
    query: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int,
    offset: int,
) -> tuple[int, list[dict[str, Any]]]:
    statement = (
        select(
            Announcement.source,
            Announcement.source_announcement_id,
            Announcement.issuer_code,
            AnnouncementVersion.id.label("version_id"),
            AnnouncementVersion.published_at,
            Extraction.id.label("analysis_id"),
            Extraction.category,
            Extraction.payload_json,
            ScoreRecord.score_status,
            ScoreRecord.importance,
            ScoreRecord.artifact_json,
            Review.id.label("review_id"),
        )
        .select_from(Extraction)
        .join(AnnouncementVersion, AnnouncementVersion.id == Extraction.announcement_version_id)
        .join(Announcement, Announcement.id == AnnouncementVersion.announcement_id)
        .join(ScoreRecord, ScoreRecord.extraction_id == Extraction.id)
        .outerjoin(
            Review,
            (Review.extraction_id == Extraction.id) & (Review.status == "open"),
        )
        .order_by(Announcement.source_announcement_id, Extraction.created_at.desc())
    )
    with engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(statement).mappings().all()]

    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        identity = (str(row["source"]), str(row["source_announcement_id"]))
        if identity not in latest:
            latest[identity] = row
    selected = list(latest.values())

    def matches(row: dict[str, Any]) -> bool:
        if source is not None and str(row["source"]) != source:
            return False
        if category is not None and str(row["category"]) != category:
            return False
        if issuer_code is not None and str(row["issuer_code"] or "") != issuer_code:
            return False
        if score_status is not None and str(row["score_status"]) != score_status:
            return False
        published = row["published_at"]
        if date_from is not None and (published is None or published < date_from):
            return False
        if date_to is not None and (published is None or published > date_to):
            return False
        if query:
            title = _payload_title(str(row["payload_json"])) or ""
            if query.casefold() not in title.casefold():
                return False
        return True

    filtered = [row for row in selected if matches(row)]
    page = filtered[offset : offset + limit]
    items = [
        {
            "source": str(row["source"]),
            "source_announcement_id": str(row["source_announcement_id"]),
            "version_id": str(row["version_id"]),
            "analysis_id": str(row["analysis_id"]),
            "category": str(row["category"]),
            "score_status": str(row["score_status"]),
            "importance": _first_str(row["importance"]),
            "title": _payload_title(str(row["payload_json"])),
            "issuer_code": _first_str(row["issuer_code"]),
            "published_at": row["published_at"],
            **_score_extras(str(row["artifact_json"])),
            "open_review": row["review_id"] is not None,
        }
        for row in page
    ]
    return len(filtered), items


def load_announcement_detail(engine: Engine, analysis_id: str) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = (
            connection.execute(
                select(
                    Extraction.id.label("analysis_id"),
                    Extraction.announcement_version_id,
                    Extraction.run_id,
                    Extraction.schema_version,
                    Extraction.source_kind,
                    Extraction.category,
                    Extraction.payload_json,
                    Extraction.validation_json,
                    Extraction.metadata_json,
                    Extraction.created_at,
                    Announcement.source,
                    Announcement.source_announcement_id,
                    Announcement.issuer_code,
                    AnnouncementVersion.id.label("version_id"),
                    AnnouncementVersion.published_at,
                    ScoreRecord.rubric_version,
                    ScoreRecord.artifact_json,
                    ScoreRecord.calculation_trace_hash,
                    Document.page_count,
                    Document.quality_status,
                )
                .select_from(Extraction)
                .join(
                    AnnouncementVersion,
                    AnnouncementVersion.id == Extraction.announcement_version_id,
                )
                .join(Announcement, Announcement.id == AnnouncementVersion.announcement_id)
                .join(ScoreRecord, ScoreRecord.extraction_id == Extraction.id)
                .outerjoin(
                    Document,
                    Document.announcement_version_id == Extraction.announcement_version_id,
                )
                .where(Extraction.id == analysis_id)
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        evidence_rows = (
            connection.execute(
                select(
                    EvidenceRecord.evidence_id,
                    EvidenceRecord.field_path,
                    EvidenceRecord.page_number,
                    EvidenceRecord.evidence_text,
                    EvidenceRecord.bbox_json,
                    EvidenceRecord.method,
                    EvidenceRecord.locatable,
                ).where(EvidenceRecord.extraction_id == analysis_id)
            )
            .mappings()
            .all()
        )
        stage_rows = (
            connection.execute(
                select(
                    StageEvent.stage,
                    StageEvent.status,
                    StageEvent.error_code,
                    StageEvent.duration_ms,
                    StageEvent.created_at,
                )
                .where(StageEvent.announcement_version_id == str(row["announcement_version_id"]))
                .order_by(StageEvent.created_at, StageEvent.id)
            )
            .mappings()
            .all()
        )
        review_row = (
            connection.execute(
                select(Review.status, Review.reasons_json)
                .where(Review.extraction_id == analysis_id)
                .order_by(Review.created_at.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )

    payload = _json_object(row["payload_json"])
    claims = payload.get("summary_claims") or []
    title = _payload_title(str(row["payload_json"]))
    validation = _json_object(row["validation_json"])
    metadata = _json_object(row["metadata_json"])
    score = _json_object(row["artifact_json"])
    return {
        "analysis_id": str(row["analysis_id"]),
        "version_id": str(row["version_id"]),
        "source": str(row["source"]),
        "source_announcement_id": str(row["source_announcement_id"]),
        "issuer_code": _first_str(row["issuer_code"]),
        "title": title,
        "category": str(row["category"]),
        "published_at": row["published_at"],
        "schema_version": str(row["schema_version"]),
        "source_kind": str(row["source_kind"]),
        "run_id": str(row["run_id"]),
        "payload": payload.get("payload") if isinstance(payload.get("payload"), dict) else None,
        "summary_claims": [
            {
                "claim_id": str(claim.get("claim_id", "")),
                "text": str(claim.get("text", "")),
                "supporting_field_paths": tuple(
                    str(path) for path in (claim.get("supporting_field_paths") or ())
                ),
                "evidence_ids": tuple(
                    str(evidence_id) for evidence_id in (claim.get("evidence_ids") or ())
                ),
                "contains_benchmark_comparison": bool(claim.get("contains_benchmark_comparison")),
            }
            for claim in claims
            if isinstance(claim, dict)
        ],
        "evidence": [_evidence_view(row) for row in evidence_rows],
        "validation": validation,
        "score": score,
        "rubric_version": str(row["rubric_version"]),
        "calculation_trace_hash": str(row["calculation_trace_hash"]),
        "review_status": str(review_row["status"]) if review_row is not None else None,
        "review_reasons": _review_reasons(review_row["reasons_json"])
        if review_row is not None
        else (),
        "stage_events": [
            {
                "stage": str(event["stage"]),
                "status": str(event["status"]),
                "error_code": _first_str(event["error_code"]),
                "duration_ms": event["duration_ms"],
                "created_at": event["created_at"],
            }
            for event in stage_rows
        ],
        "page_count": row["page_count"],
        "document_quality_status": _first_str(row["quality_status"]),
        "model": {
            key: metadata[key]
            for key in sorted(_MODEL_METADATA_KEYS)
            if key in metadata and metadata[key] is not None
        },
    }


def load_page_text(
    engine: Engine, version_id: str, page_number: int
) -> dict[str, Any] | None:
    with engine.connect() as connection:
        document = (
            connection.execute(
                select(Document.id, Document.page_count).where(
                    Document.announcement_version_id == version_id
                )
            )
            .mappings()
            .first()
        )
        if document is None:
            return None
        page = (
            connection.execute(
                select(Page.blocks_json, Page.quality_json, Page.is_usable).where(
                    Page.document_id == str(document["id"]), Page.page_number == page_number
                )
            )
            .mappings()
            .first()
        )
        if page is None:
            return None
        evidence_rows = (
            connection.execute(
                select(
                    EvidenceRecord.evidence_id,
                    EvidenceRecord.field_path,
                    EvidenceRecord.page_number,
                    EvidenceRecord.evidence_text,
                    EvidenceRecord.bbox_json,
                    EvidenceRecord.method,
                    EvidenceRecord.locatable,
                )
                .join(
                    Extraction,
                    Extraction.id == EvidenceRecord.extraction_id,
                )
                .where(
                    Extraction.announcement_version_id == version_id,
                    EvidenceRecord.page_number == page_number,
                )
            )
            .mappings()
            .all()
        )
    try:
        blocks = json.loads(str(page["blocks_json"]))
    except json.JSONDecodeError:
        blocks = []
    evidence = [_evidence_view(row) for row in evidence_rows]
    evidence_boxes = {
        view["evidence_id"]: view["bbox"] for view in evidence if view["bbox"] is not None
    }
    block_views = []
    for block in blocks:
        if not isinstance(block, list) or len(block) < 5:
            continue
        try:
            x0, y0, x1, y1 = (float(value) for value in block[:4])
        except (TypeError, ValueError):
            continue
        text = str(block[4]).strip()
        matched: set[str] = set()
        for view in evidence:
            box = evidence_boxes[view["evidence_id"]]
            if box is not None and _intersects((x0, y0, x1, y1), box):
                matched.add(view["evidence_id"])
        if not matched:
            compact_text = _compact(text)
            for view in evidence:
                evidence_text = _compact(view["evidence_text"])
                if evidence_text and evidence_text in compact_text:
                    matched.add(view["evidence_id"])
        if text or matched:
            block_views.append(
                {
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                    "text": text,
                    "evidence_ids": tuple(sorted(matched)),
                }
            )
    quality = _json_object(str(page["quality_json"]))
    return {
        "version_id": version_id,
        "page_number": page_number,
        "page_count": int(document["page_count"]),
        "usable": bool(page["is_usable"]),
        "blocks": block_views,
        "evidence": evidence,
        "quality": quality,
    }


def list_runs(
    engine: Engine, *, status: str | None = None, limit: int
) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        counts = (
            select(
                StageEvent.run_id.label("run_id"),
                func.count().label("event_count"),
                func.sum(
                    case((StageEvent.status.in_(_FAILED_STAGE_STATUSES), 1), else_=0)
                ).label("failed_count"),
            )
            .group_by(StageEvent.run_id)
            .subquery()
        )
        statement = (
            select(
                AnalysisRun.id,
                AnalysisRun.mode,
                AnalysisRun.status,
                AnalysisRun.started_at,
                AnalysisRun.completed_at,
                func.coalesce(counts.c.event_count, 0).label("stage_event_count"),
                func.coalesce(counts.c.failed_count, 0).label("failed_stage_count"),
            )
            .outerjoin(counts, counts.c.run_id == AnalysisRun.id)
            .order_by(AnalysisRun.started_at.desc())
            .limit(limit)
        )
        if status is not None:
            statement = statement.where(AnalysisRun.status == status)
        rows = connection.execute(statement).mappings().all()
        return [
            {
                "id": str(row["id"]),
                "mode": str(row["mode"]),
                "status": str(row["status"]),
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                "stage_event_count": int(row["stage_event_count"]),
                "failed_stage_count": int(row["failed_stage_count"]),
            }
            for row in rows
        ]


def load_run(engine: Engine, run_id: str) -> dict[str, Any] | None:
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
            return None
        stages = (
            connection.execute(
                select(
                    StageEvent.stage,
                    StageEvent.status,
                    StageEvent.error_code,
                    StageEvent.duration_ms,
                    StageEvent.created_at,
                )
                .where(StageEvent.run_id == run_id)
                .order_by(StageEvent.created_at, StageEvent.id)
            )
            .mappings()
            .all()
        )
    stage_views = [
        {
            "stage": str(stage["stage"]),
            "status": str(stage["status"]),
            "error_code": _first_str(stage["error_code"]),
            "duration_ms": stage["duration_ms"],
            "created_at": stage["created_at"],
        }
        for stage in stages
    ]
    return {
        "id": str(row["id"]),
        "mode": str(row["mode"]),
        "status": str(row["status"]),
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "stage_events": stage_views,
        "failure_reasons": tuple(
            sorted(
                {
                    f"{view['stage']}:{view['error_code']}"
                    for view in stage_views
                    if view["status"] in _FAILED_STAGE_STATUSES
                }
            )
        ),
    }


def model_call_stats(engine: Engine) -> dict[str, Any]:
    with engine.connect() as connection:
        provider_rows = (
            connection.execute(
                select(
                    ProviderCall.model_id,
                    ProviderCall.stage,
                    ProviderCall.status,
                    ProviderCall.input_tokens,
                    ProviderCall.output_tokens,
                    ProviderCall.latency_ms,
                )
            )
            .mappings()
            .all()
        )
        generation_rows = (
            connection.execute(
                select(ChunkGeneration.mode, ChunkGeneration.usage_json)
            )
            .mappings()
            .all()
        )

    def aggregate(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for row in rows:
            bucket = buckets.setdefault(
                str(row[key]),
                {"calls": 0, "succeeded": 0, "failed": 0, "input_tokens": 0,
                 "output_tokens": 0, "latency_sum": 0, "latency_count": 0},
            )
            bucket["calls"] += 1
            succeeded = str(row["status"]) == "succeeded"
            bucket["succeeded"] += int(succeeded)
            bucket["failed"] += int(not succeeded)
            bucket["input_tokens"] += int(row["input_tokens"] or 0)
            bucket["output_tokens"] += int(row["output_tokens"] or 0)
            if row["latency_ms"] is not None:
                bucket["latency_sum"] += int(row["latency_ms"])
                bucket["latency_count"] += 1
        return buckets

    def usage_view(bucket: dict[str, Any], name: str) -> dict[str, Any]:
        return {
            "key": name,
            "calls": bucket["calls"],
            "succeeded": bucket["succeeded"],
            "failed": bucket["failed"],
            "input_tokens": bucket["input_tokens"],
            "output_tokens": bucket["output_tokens"],
            "avg_latency_ms": (
                round(bucket["latency_sum"] / bucket["latency_count"], 1)
                if bucket["latency_count"]
                else None
            ),
        }

    provider_rows = [dict(row) for row in provider_rows]
    by_model = aggregate(provider_rows, "model_id")
    by_stage = aggregate(provider_rows, "stage")

    generation_total = len(generation_rows)
    generation_live = 0
    generation_input = 0
    generation_output = 0
    for row in generation_rows:
        usage = _json_object(row["usage_json"])
        if str(row["mode"]) == "live":
            generation_live += 1
        generation_input += int(usage.get("input_tokens") or 0)
        generation_output += int(usage.get("output_tokens") or 0)

    provider_total = len(provider_rows)
    provider_succeeded = sum(1 for row in provider_rows if str(row["status"]) == "succeeded")
    provider_input = sum(int(row["input_tokens"] or 0) for row in provider_rows)
    provider_output = sum(int(row["output_tokens"] or 0) for row in provider_rows)
    latencies = [int(row["latency_ms"]) for row in provider_rows if row["latency_ms"] is not None]
    return {
        "provider_call_total": provider_total,
        "provider_call_succeeded": provider_succeeded,
        "provider_call_failed": provider_total - provider_succeeded,
        "provider_input_tokens": provider_input,
        "provider_output_tokens": provider_output,
        "provider_avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "generation_total": generation_total,
        "generation_live": generation_live,
        "generation_replay": generation_total - generation_live,
        "generation_input_tokens": generation_input,
        "generation_output_tokens": generation_output,
        "by_model": tuple(usage_view(bucket, name) for name, bucket in sorted(by_model.items())),
        "by_stage": tuple(usage_view(bucket, name) for name, bucket in sorted(by_stage.items())),
    }


def list_reviews(
    engine: Engine, *, status: str = "open", limit: int
) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = (
            connection.execute(
                select(
                    Review.id.label("review_id"),
                    Review.extraction_id,
                    Review.reasons_json,
                    Review.created_at,
                    Extraction.category,
                    Extraction.payload_json,
                    Announcement.source,
                    Announcement.source_announcement_id,
                )
                .join(Extraction, Extraction.id == Review.extraction_id)
                .join(
                    AnnouncementVersion,
                    AnnouncementVersion.id == Extraction.announcement_version_id,
                )
                .join(Announcement, Announcement.id == AnnouncementVersion.announcement_id)
                .where(Review.status == status)
                .order_by(Review.created_at)
                .limit(limit)
            )
            .mappings()
            .all()
        )
    return [
        {
            "review_id": str(row["review_id"]),
            "extraction_id": str(row["extraction_id"]),
            "source": str(row["source"]),
            "source_announcement_id": str(row["source_announcement_id"]),
            "category": str(row["category"]),
            "title": _payload_title(str(row["payload_json"])),
            "reasons": _review_reasons(row["reasons_json"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _evidence_view(row: dict[str, Any]) -> dict[str, Any]:
    bbox = None
    if row["bbox_json"]:
        try:
            parsed = json.loads(str(row["bbox_json"]))
            if isinstance(parsed, list) and len(parsed) == 4:
                bbox = tuple(float(value) for value in parsed)
        except (json.JSONDecodeError, TypeError, ValueError):
            bbox = None
    return {
        "evidence_id": str(row["evidence_id"]),
        "field_path": str(row["field_path"]),
        "page_number": int(row["page_number"]),
        "evidence_text": str(row["evidence_text"]),
        "bbox": bbox,
        "method": str(row["method"]),
        "locatable": bool(row["locatable"]),
    }


def _review_reasons(serialized: object) -> tuple[str, ...]:
    try:
        value: object = json.loads(str(serialized))
    except json.JSONDecodeError:
        return ("review reason metadata is invalid",)
    if not isinstance(value, list):
        return ("review reason metadata is invalid",)
    return tuple(str(item) for item in value)


def _compact(text: str) -> str:
    return "".join(text.split())


def _intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    overlap_x = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    overlap_y = max(0.0, min(ay1, by1) - max(ay0, by0))
    if overlap_x <= 0 or overlap_y <= 0:
        return False
    area_a = max(ax1 - ax0, 0.0) * max(ay1 - ay0, 0.0)
    area_b = max(bx1 - bx0, 0.0) * max(by1 - by0, 0.0)
    return overlap_x * overlap_y / max(min(area_a, area_b), 1e-9) >= 0.5
