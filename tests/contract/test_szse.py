from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from app.adapters.sources.resilience import (
    CircuitBreaker,
    RequestExecutor,
    RetryPolicy,
    SourceRequestError,
    TokenBucket,
)
from app.adapters.sources.szse import SZSE_SOURCE_CONTRACT, SzseAdapter, SzseQuery
from app.errors import ErrorCode

FIXTURES = Path(__file__).parents[1] / "fixtures" / "http"


class ManualClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    def now(self) -> datetime:
        return datetime(2026, 8, 14, tzinfo=UTC)

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


def _executor(clock: ManualClock, *, max_retries: int = 0) -> RequestExecutor:
    return RequestExecutor(
        limiter=TokenBucket(rate=1, capacity=1, clock=clock),
        circuit=CircuitBreaker(failure_threshold=5, cooldown_seconds=120, clock=clock),
        retry_policy=RetryPolicy(max_retries=max_retries, jitter_ratio=0),
        clock=clock,
    )


def _adapter(
    handler: httpx.MockTransport, *, clock: ManualClock | None = None, max_retries: int = 0
) -> tuple[SzseAdapter, httpx.Client]:
    clock = clock or ManualClock()
    client = httpx.Client(transport=handler)
    return (
        SzseAdapter(
            client=client,
            request_executor=_executor(clock, max_retries=max_retries),
            user_agent="financial-announcement-agent/0.1 (offline contract test)",
        ),
        client,
    )


def _query(**updates: object) -> SzseQuery:
    return SzseQuery(
        start_date=date(2026, 8, 13),
        end_date=date(2026, 8, 13),
        **updates,
    )


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_contract_records_live_pdf_parse_smoke() -> None:
    assert SZSE_SOURCE_CONTRACT["verification_status"] == "live_pdf_parse_smoke_verified"
    assert SZSE_SOURCE_CONTRACT["method"] == "POST_JSON"
    assert SZSE_SOURCE_CONTRACT["channel_code"] == "listedNotice_disc"
    assert SZSE_SOURCE_CONTRACT["legal_scope"] == "noncommercial research sample only"
    assert "disc.static.szse.cn" in SZSE_SOURCE_CONTRACT["allowed_pdf_hosts"]
    assert SZSE_SOURCE_CONTRACT["pdf_download_status"] == (
        "live_download_and_native_parse_verified"
    )


def test_normal_json_maps_records_with_alias_fields_and_safe_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["referer"] == (
            "https://www.szse.cn/disclosure/listed/notice/index.html"
        )
        assert request.headers["x-request-type"] == "ajax"
        assert "random=0." in str(request.url)
        body = request.content.decode("utf-8")
        assert '"seDate"' in body and "2026-08-13" in body
        assert '"channelCode"' in body and "listedNotice_disc" in body
        assert '"pageSize":50' in body
        assert '"pageNum"' in body
        return httpx.Response(
            200,
            content=_fixture("szse_normal.json"),
            headers={
                "Content-Type": "application/json;charset=UTF-8",
                "ETag": "safe-etag",
                "Set-Cookie": "must-not-persist=secret",
            },
        )

    adapter, client = _adapter(httpx.MockTransport(handler))
    try:
        result = adapter.discover(_query())
    finally:
        client.close()
    assert [record.source_announcement_id for record in result.records] == [
        "szse-20001",
        "szse-20002",
    ]
    first, second = result.records
    assert first.source == "szse"
    assert first.market == "sz"
    assert first.title == "关于签订重大合同的公告"
    assert first.issuer_code == "000001"
    assert first.issuer_name == "平安银行"
    assert first.pdf_url == (
        "https://disc.static.szse.cn/disc/disk03/finalpage/2026-08-13/"
        "042c3dd8-8f49-452c-ab80-2d5f1862d32f.PDF"
    )
    assert first.publish_at_utc == datetime(2026, 8, 13, 8, tzinfo=UTC)
    assert first.raw_record_path == "/pages/0/body/data/0"
    # Second record uses the alternate alias keys (id/psAddress/announcementTitle/secPubDate).
    assert second.source_announcement_id == "szse-20002"
    assert second.title == "2026年半年度业绩预告"
    assert second.publish_at_utc == datetime(2026, 8, 11, 16, tzinfo=UTC)
    assert result.stopped_reason == "source_total"
    assert result.pages[0].requested_source == result.pages[0].actual_source == "szse"
    assert result.pages[0].raw_response.response_headers == {
        "content-type": "application/json;charset=UTF-8",
        "etag": "safe-etag",
    }


def test_empty_page_stops_cleanly() -> None:
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=_fixture("szse_empty.json"),
                headers={"Content-Type": "application/json"},
            )
        )
    )
    try:
        result = adapter.discover(_query())
    finally:
        client.close()
    assert result.records == ()
    assert result.stopped_reason == "empty_page"


def test_pagination_walks_pages_and_stops_at_source_total() -> None:
    fixtures_by_page = {
        1: _fixture("szse_pagination_page1.json"),
        2: _fixture("szse_pagination_page2.json"),
    }
    seen_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        page_number = int(json.loads(request.content)["pageNum"])
        seen_pages.append(page_number)
        return httpx.Response(
            200,
            content=fixtures_by_page[page_number],
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler))
    try:
        result = adapter.discover(_query(page_size=2, page_limit=10))
    finally:
        client.close()
    assert seen_pages == [1, 2]
    assert len(result.records) == 4
    assert result.source_total == 4
    assert result.stopped_reason == "source_total"


def test_missing_required_record_field_fails_closed() -> None:
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=_fixture("szse_missing_field.json"),
                headers={"Content-Type": "application/json"},
            )
        )
    )
    try:
        with pytest.raises(SourceRequestError) as captured:
            adapter.discover(_query())
    finally:
        client.close()
    assert captured.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH
    assert "attachPath" in str(captured.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://www.szse.cn/api/disc/announcement/annList",
        "https://www.szse.cn.evil.example/api/disc/announcement/annList",
        "https://user:pass@www.szse.cn/api/disc/announcement/annList",
        "https://www.szse.cn/other/path",
    ],
)
def test_endpoint_is_exactly_allowlisted(endpoint: str) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    try:
        with pytest.raises(ValueError, match="exact allowlisted"):
            SzseAdapter(
                client=client,
                request_executor=_executor(ManualClock()),
                user_agent="test-agent",
                endpoint=endpoint,
            )
    finally:
        client.close()


def test_metadata_redirect_is_never_followed() -> None:
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                302,
                headers={"Location": "https://evil.example/landing"},
            )
        )
    )
    try:
        with pytest.raises(SourceRequestError) as captured:
            adapter.discover(_query())
    finally:
        client.close()
    assert captured.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH
    assert "redirect" in str(captured.value).lower()


def test_rate_limited_metadata_raises_source_rate_limited() -> None:
    clock = ManualClock()
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                429,
                headers={"Retry-After": "1"},
                json={"data": [], "announceCount": 0},
            )
        ),
        clock=clock,
        max_retries=2,
    )
    try:
        with pytest.raises(SourceRequestError) as captured:
            adapter.discover(_query())
    finally:
        client.close()
    assert captured.value.code == ErrorCode.SOURCE_RATE_LIMITED
    assert captured.value.status_code == 429


def test_invalid_json_and_missing_data_fail_closed() -> None:
    bodies = (
        b"not json at all",
        b'{"announceCount": 0}',
        b'{"data": "not-a-list", "announceCount": 0}',
    )
    for body in bodies:
        adapter, client = _adapter(
            httpx.MockTransport(
                lambda request, body=body: httpx.Response(
                    200, content=body, headers={"Content-Type": "application/json"}
                )
            )
        )
        try:
            with pytest.raises(SourceRequestError) as captured:
                adapter.discover(_query())
        finally:
            client.close()
        assert captured.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH


@pytest.mark.parametrize(
    "attach_path",
    [
        "https://evil.example/x.pdf",
        "disc/disk01/finalpage/2026-08-13/note.txt",
        "//user:pass@disc.static.szse.cn/disc/disk01/finalpage/x.PDF",
    ],
)
def test_malicious_attach_paths_are_rejected(attach_path: str) -> None:
    from app.adapters.sources.szse import _pdf_url

    with pytest.raises(SourceRequestError) as captured:
        _pdf_url(attach_path)
    assert captured.value.code == ErrorCode.SOURCE_CONTRACT_MISMATCH


def test_pdf_url_strips_query_and_fragment() -> None:
    from app.adapters.sources.szse import _pdf_url

    url = _pdf_url("disc/disk03/finalpage/2025-04-17/042c3dd8-8f49-452c-ab80-2d5f1862d32f.PDF")
    assert url == (
        "https://disc.static.szse.cn/disc/disk03/finalpage/2025-04-17/"
        "042c3dd8-8f49-452c-ab80-2d5f1862d32f.PDF"
    )


def test_keyword_and_stock_code_enter_payload() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(
            200,
            content=_fixture("szse_empty.json"),
            headers={"Content-Type": "application/json"},
        )

    adapter, client = _adapter(httpx.MockTransport(handler))
    try:
        adapter.discover(_query(keyword="业绩预告", stock_code="000001"))
    finally:
        client.close()
    body = str(captured["body"])
    assert '"keyword"' in body and "业绩预告" in body
    assert '"stock"' in body and "000001" in body
