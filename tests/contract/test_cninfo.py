from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from app.adapters.sources.cninfo import (
    CNINFO_SOURCE_CONTRACT,
    CninfoAdapter,
    CninfoQuery,
)
from app.adapters.sources.resilience import (
    CircuitBreaker,
    RequestExecutor,
    RetryPolicy,
    SourceRequestError,
    TokenBucket,
)
from app.errors import ErrorCode

FIXTURES = Path(__file__).parents[1] / "fixtures" / "http"


class ManualClock:
    def __init__(self) -> None:
        self.elapsed = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.elapsed

    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _executor(
    clock: ManualClock,
    *,
    retries: int = 3,
    threshold: int = 20,
    cooldown: float = 120,
) -> RequestExecutor:
    return RequestExecutor(
        limiter=TokenBucket(rate=1, capacity=1, clock=clock),
        circuit=CircuitBreaker(
            failure_threshold=threshold,
            cooldown_seconds=cooldown,
            clock=clock,
        ),
        retry_policy=RetryPolicy(max_retries=retries, jitter_ratio=0),
        clock=clock,
        random_value=lambda: 0.5,
    )


def _query(*, page_size: int = 2, page_limit: int = 5) -> CninfoQuery:
    return CninfoQuery(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 2),
        category="earnings_forecast",
        market="sz",
        page_size=page_size,
        page_limit=page_limit,
    )


def _adapter(
    handler: httpx.MockTransport,
    clock: ManualClock,
    **executor_args: int,
) -> tuple[CninfoAdapter, httpx.Client]:
    client = httpx.Client(transport=handler)
    adapter = CninfoAdapter(
        client=client,
        request_executor=_executor(clock, **executor_args),
        user_agent="financial-announcement-agent/0.1 (offline contract test)",
    )
    return adapter, client


def test_contract_records_live_smoke_verification() -> None:
    assert CNINFO_SOURCE_CONTRACT["verification_status"] == "live_smoke_verified"
    assert CNINFO_SOURCE_CONTRACT["method"] == "POST"
    assert CNINFO_SOURCE_CONTRACT["required_record_fields"] == [
        "announcementId",
        "adjunctUrl",
    ]


def test_live_observed_null_announcements_normalizes_to_empty_page() -> None:
    clock = ManualClock()
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"announcements": None, "totalAnnouncement": 0},
                headers={"Content-Type": "application/json"},
            )
        ),
        clock,
    )
    try:
        result = adapter.discover(_query())
    finally:
        client.close()
    assert result.records == ()
    assert result.stopped_reason == "empty_page"


def test_normal_fixture_maps_string_identity_and_sanitizes_headers() -> None:
    clock = ManualClock()

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.read().decode())
        assert form["plate"] == ["sz"]
        assert form["column"] == ["szse"]
        assert form["category"] == ["category_yjygjxz_szsh"]
        assert request.headers["user-agent"].startswith("financial-announcement-agent/")
        return httpx.Response(
            200,
            content=_fixture("cninfo_normal.json"),
            headers={
                "Content-Type": "application/json",
                "ETag": "synthetic-etag",
                "Set-Cookie": "must-never-persist=secret",
                "Authorization": "synthetic-auth-header",
                "X-Unapproved": "not-stored",
            },
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        result = adapter.discover(_query())
    finally:
        client.close()

    assert [record.source_announcement_id for record in result.records] == ["10001", "10002"]
    assert result.records[0].source_query_category == "category_yjygjxz_szsh"
    assert (
        result.records[0].pdf_url == "https://static.cninfo.com.cn/finalpage/2026-01-02/10001.PDF"
    )
    assert result.records[0].raw_record_path == "/pages/0/body/announcements/0"
    assert result.stopped_reason == "source_total"
    stored_headers = result.pages[0].raw_response.response_headers
    assert stored_headers == {"content-type": "application/json", "etag": "synthetic-etag"}
    assert b"must-never-persist" not in result.pages[0].raw_response.body
    assert result.pages[0].requested_source == result.pages[0].actual_source == "cninfo"


def test_major_contract_query_is_keyword_narrowed_and_highlight_is_removed() -> None:
    clock = ManualClock()

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.read().decode())
        assert form["category"] == ["category_rcjy_szsh"]
        assert form["searchkey"] == ["重大合同"]
        return httpx.Response(
            200,
            json={
                "totalAnnouncement": 1,
                "announcements": [
                    {
                        "announcementId": "live-shape-1",
                        "adjunctUrl": "finalpage/2026-08-12/live-shape-1.PDF",
                        "announcementTitle": "关于签订<em>重大</em><em>合同</em>的公告",
                    }
                ],
            },
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    query = _query(page_size=1).model_copy(update={"category": "major_contract"})
    try:
        result = adapter.discover(query)
    finally:
        client.close()
    assert result.records[0].title == "关于签订重大合同的公告"


def test_empty_fixture_stops_on_empty_page() -> None:
    clock = ManualClock()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=_fixture("cninfo_empty.json"),
            headers={"Content-Type": "application/json"},
        )
    )
    adapter, client = _adapter(transport, clock)
    try:
        result = adapter.discover(_query())
    finally:
        client.close()
    assert result.records == ()
    assert len(result.pages) == 1
    assert result.stopped_reason == "empty_page"


def test_missing_top_level_announcements_fails_closed() -> None:
    clock = ManualClock()
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"totalAnnouncement": 0},
                headers={"Content-Type": "application/json"},
            )
        ),
        clock,
    )
    try:
        with pytest.raises(SourceRequestError) as raised:
            adapter.discover(_query())
    finally:
        client.close()
    assert raised.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH


def test_metadata_wrong_mime_fails_closed() -> None:
    clock = ManualClock()
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=b'{"announcements":[]}',
                headers={"Content-Type": "text/html"},
            )
        ),
        clock,
    )
    try:
        with pytest.raises(SourceRequestError, match="MIME"):
            adapter.discover(_query())
    finally:
        client.close()


def test_pagination_stops_when_source_total_is_reached() -> None:
    clock = ManualClock()
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(request.read().decode())["pageNum"][0])
        requested_pages.append(page)
        fixture = "cninfo_pagination_page1.json" if page == 1 else "cninfo_pagination_page2.json"
        return httpx.Response(
            200,
            content=_fixture(fixture),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        result = adapter.discover(_query(page_size=2))
    finally:
        client.close()
    assert requested_pages == [1, 2]
    assert len(result.records) == 3
    assert result.stopped_reason == "source_total"


def test_source_cookie_is_not_replayed_across_pages() -> None:
    clock = ManualClock()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        page = int(parse_qs(request.read().decode())["pageNum"][0])
        fixture = "cninfo_pagination_page1.json" if page == 1 else "cninfo_pagination_page2.json"
        return httpx.Response(
            200,
            content=_fixture(fixture),
            headers={
                "Content-Type": "application/json",
                "Set-Cookie": "session=must-not-replay",
            },
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        result = adapter.discover(_query(page_size=2))
    finally:
        client.close()
    assert len(result.pages) == 2


def test_missing_required_record_field_fails_closed() -> None:
    clock = ManualClock()
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=_fixture("cninfo_missing_field.json"),
                headers={"Content-Type": "application/json"},
            )
        ),
        clock,
    )
    try:
        with pytest.raises(SourceRequestError) as raised:
            adapter.discover(_query())
    finally:
        client.close()
    assert raised.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_retryable_statuses_use_finite_retry_budget(status: int) -> None:
    clock = ManualClock()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status, headers={"Retry-After": "7"})
        return httpx.Response(
            200,
            content=_fixture("cninfo_empty.json"),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        result = adapter.discover(_query())
    finally:
        client.close()
    assert result.records == ()
    assert attempts == 2
    assert 7.0 in clock.sleeps


def test_timeout_is_retried_without_real_sleep() -> None:
    clock = ManualClock()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        return httpx.Response(
            200,
            content=_fixture("cninfo_empty.json"),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        adapter.discover(_query())
    finally:
        client.close()
    assert attempts == 2
    assert clock.sleeps


def test_circuit_opens_then_allows_half_open_probe_after_cooldown() -> None:
    clock = ManualClock()
    fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(503)
        return httpx.Response(
            200,
            content=_fixture("cninfo_empty.json"),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(
        httpx.MockTransport(handler),
        clock,
        retries=0,
        threshold=1,
        cooldown=10,
    )
    try:
        with pytest.raises(SourceRequestError):
            adapter.discover(_query())
        assert adapter.request_executor.circuit.state == "open"
        with pytest.raises(SourceRequestError) as raised:
            adapter.discover(_query())
        assert raised.value.code == ErrorCode.SOURCE_CIRCUIT_OPEN
        clock.sleep(10)
        fail = False
        adapter.discover(_query())
        assert adapter.request_executor.circuit.state == "closed"
    finally:
        client.close()


def test_retry_after_is_honored_even_when_longer_than_backoff_cap() -> None:
    clock = ManualClock()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "45"})
        return httpx.Response(
            200,
            content=_fixture("cninfo_empty.json"),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler), clock)
    try:
        adapter.discover(_query())
    finally:
        client.close()
    assert 45.0 in clock.sleeps
