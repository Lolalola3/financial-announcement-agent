from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, timedelta

from app.adapters.sources.cninfo import CninfoQuery, SourceAnnouncement
from app.pipeline.manifest import build_coverage_manifest, stable_records


def _record(
    identity: str,
    *,
    issuer: str,
    market: str,
    category: str = "earnings_forecast",
    minute: int = 0,
) -> SourceAnnouncement:
    return SourceAnnouncement(
        source_announcement_id=identity,
        adjunct_url=f"finalpage/{identity}.pdf",
        pdf_url=f"https://static.cninfo.com.cn/finalpage/{identity}.pdf",
        title=identity,
        issuer_code=issuer,
        issuer_name=f"issuer-{issuer}",
        publish_at_utc=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minute),
        market=market,
        category=category,
        source_query_category="synthetic_candidate_category",
        raw_record_path=f"/records/{identity}",
    )


def _query(category: str = "earnings_forecast", market: str = "sz") -> CninfoQuery:
    return CninfoQuery(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 2),
        category=category,  # type: ignore[arg-type]
        market=market,  # type: ignore[arg-type]
        page_size=30,
        page_limit=3,
    )


def test_stable_records_deduplicates_logical_identity_and_sorts() -> None:
    late = _record("2", issuer="000002", market="sz", minute=2)
    early = _record("1", issuer="000001", market="sh", minute=1)
    duplicate = early.model_copy(update={"title": "same logical record from another page"})
    result = stable_records([late, duplicate, early])
    assert [record.source_announcement_id for record in result] == ["1", "2"]


def test_manifest_is_deterministic_with_sha256_seed_rank() -> None:
    records = [
        _record(str(index), issuer=f"{index:06d}", market=("sz", "sh", "bj")[index % 3])
        for index in range(12)
    ]
    args = dict(
        records=records,
        queries=[_query()],
        fetched_at=datetime(2026, 1, 3, tzinfo=UTC),
        pages_fetched=2,
        source_total=12,
        seed="coverage-seed-v1",
        requested_per_category=8,
    )
    first = build_coverage_manifest(**args)
    second = build_coverage_manifest(**args)
    reversed_input = build_coverage_manifest(**{**args, "records": list(reversed(records))})
    reversed_queries = build_coverage_manifest(
        **{**args, "queries": list(reversed(args["queries"]))}
    )
    assert first == second == reversed_input == reversed_queries
    assert len(first.manifest_sha256) == 64
    assert all(len(selection.sample_hash) == 64 for selection in first.selections)


def test_market_rotation_and_issuer_category_limit() -> None:
    records = [
        _record("sz-a", issuer="000001", market="sz"),
        _record("sz-b", issuer="000001", market="sz"),
        _record("sz-c", issuer="000001", market="sz"),
        _record("sz-d", issuer="000004", market="sz"),
        _record("sh-a", issuer="600001", market="sh"),
        _record("bj-a", issuer="830001", market="bj"),
    ]
    manifest = build_coverage_manifest(
        records=records,
        queries=[_query()],
        fetched_at=datetime(2026, 1, 3, tzinfo=UTC),
        pages_fetched=1,
        source_total=len(records),
        seed="seed",
        requested_per_category=6,
    )
    selected = [item.record for item in manifest.selections]
    assert {record.market for record in selected} == {"sz", "sh", "bj"}
    assert {item.selection_reason for item in manifest.selections[:3]} == {"market_rotation"}
    issuer_counts = Counter(record.issuer_code for record in selected)
    assert max(issuer_counts.values()) <= 2
    shortfall = manifest.shortfalls[0]
    assert shortfall.missing == 1


def test_bj_shortfall_is_recorded_without_expanding_query_window() -> None:
    records = [
        _record("sz-1", issuer="000001", market="sz"),
        _record("sh-1", issuer="600001", market="sh"),
        _record("sh-2", issuer="600002", market="sh"),
    ]
    manifest = build_coverage_manifest(
        records=records,
        queries=[_query("earnings_forecast", "sz")],
        fetched_at=datetime(2026, 1, 3, tzinfo=UTC),
        pages_fetched=1,
        source_total=3,
        seed="seed",
        requested_per_category=4,
    )
    assert manifest.shortfalls[0].missing == 1
    assert "bj" in manifest.shortfalls[0].missing_markets
    assert manifest.query_parameters[0]["start_date"] == "2026-01-01"
    assert manifest.query_parameters[0]["end_date"] == "2026-01-02"
