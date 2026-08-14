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
from app.adapters.sources.sse import SSE_SOURCE_CONTRACT, SseAdapter, SseQuery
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


def _executor(clock: ManualClock) -> RequestExecutor:
    return RequestExecutor(
        limiter=TokenBucket(rate=1, capacity=1, clock=clock),
        circuit=CircuitBreaker(failure_threshold=5, cooldown_seconds=120, clock=clock),
        retry_policy=RetryPolicy(max_retries=0, jitter_ratio=0),
        clock=clock,
    )


def _adapter(
    handler: httpx.MockTransport,
) -> tuple[SseAdapter, httpx.Client]:
    clock = ManualClock()
    client = httpx.Client(transport=handler)
    return (
        SseAdapter(
            client=client,
            request_executor=_executor(clock),
            user_agent="financial-announcement-agent/0.1 (offline contract test)",
        ),
        client,
    )


def _query(**updates: object) -> SseQuery:
    return SseQuery(
        start_date=date(2026, 8, 13),
        end_date=date(2026, 8, 13),
        **updates,
    )


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_contract_records_official_low_frequency_smoke() -> None:
    assert SSE_SOURCE_CONTRACT["verification_status"] == "metadata_live_smoke_verified"
    assert SSE_SOURCE_CONTRACT["method"] == "GET_JSONP"
    assert SSE_SOURCE_CONTRACT["legal_scope"] == "noncommercial research sample only"
    assert SSE_SOURCE_CONTRACT["response_records_path"] == "/result/*/*"
    assert SSE_SOURCE_CONTRACT["pdf_download_status"].startswith("source_anti_bot_blocked")


def test_normal_jsonp_maps_records_and_sanitizes_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["jsonCallBack"] == "sseContractCallback"
        assert params["pageHelp.pageNo"] == "1"
        assert params["pageHelp.beginPage"] == "1"
        assert params["stockType"] == "2"
        assert request.headers["referer"].startswith("https://www.sse.com.cn/")
        return httpx.Response(
            200,
            content=_fixture("sse_normal.jsonp"),
            headers={
                "Content-Type": "application/json;charset=UTF-8",
                "ETag": "safe-etag",
                "Set-Cookie": "must-not-persist=secret",
            },
        )

    adapter, client = _adapter(httpx.MockTransport(handler))
    try:
        result = adapter.discover(_query(stock_type="star"))
    finally:
        client.close()
    assert [record.source_announcement_id for record in result.records] == [
        "sse-10001",
        "sse-10002",
    ]
    first = result.records[0]
    assert first.source == "sse"
    assert first.market == "sh"
    assert first.title == "关于签订重大合同的公告"
    assert first.pdf_url.startswith("https://static.sse.com.cn/")
    assert first.publish_at_utc == datetime(2026, 8, 12, 16, tzinfo=UTC)
    assert first.raw_record_path == "/pages/0/body/result/0/0"
    assert result.stopped_reason == "source_total"
    assert result.pages[0].requested_source == result.pages[0].actual_source == "sse"
    assert result.pages[0].raw_response.response_headers == {
        "content-type": "application/json;charset=UTF-8",
        "etag": "safe-etag",
    }


def test_empty_nested_result_stops_cleanly() -> None:
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=_fixture("sse_empty.jsonp"),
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


def test_missing_required_record_field_fails_closed() -> None:
    adapter, client = _adapter(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=_fixture("sse_missing_field.jsonp"),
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
    assert "URL" in str(captured.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://query.sse.com.cn/security/stock/queryCompanyBulletinNew.do",
        "https://query.sse.com.cn.evil.example/security/stock/queryCompanyBulletinNew.do",
        "https://user:pass@query.sse.com.cn/security/stock/queryCompanyBulletinNew.do",
        "https://query.sse.com.cn/other",
    ],
)
def test_endpoint_is_exactly_allowlisted(endpoint: str) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    try:
        with pytest.raises(ValueError, match="exact allowlisted"):
            SseAdapter(
                client=client,
                request_executor=_executor(ManualClock()),
                user_agent="test-agent",
                endpoint=endpoint,
            )
    finally:
        client.close()


def test_invalid_jsonp_wrapper_and_malicious_pdf_host_are_rejected() -> None:
    bodies = (
        b'{"result":[[]],"pageHelp":{"total":0}}',
        (
            b'sseContractCallback({"result":[[{"ORG_BULLETIN_ID":"x",'
            b'"URL":"https://evil.example/x.pdf","TITLE":"x","SSEDATE":"2026-08-13"}]],'
            b'"pageHelp":{"total":1}})'
        ),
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
