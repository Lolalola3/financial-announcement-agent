"""Shanghai Stock Exchange listed-company announcement adapter.

This is a Shanghai-market fallback, not an all-A-share replacement.  The frozen
contract follows the SSE official announcement page and its current public
frontend request shape.  Callers must keep network use explicit and low-rate.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.adapters.sources.cninfo import RawSourceResponse, SourceAnnouncement, SourcePage
from app.adapters.sources.resilience import RequestExecutor, SourceRequestError
from app.errors import ErrorCode

SSE_SOURCE_CONTRACT: dict[str, Any] = {
    "version": "sse_source_contract_v1",
    "verification_status": "metadata_live_smoke_verified",
    "announcement_page": "https://www.sse.com.cn/disclosure/listedinfo/announcement/",
    "endpoint": "https://query.sse.com.cn/security/stock/queryCompanyBulletinNew.do",
    "method": "GET_JSONP",
    "callback": "sseContractCallback",
    "response_records_path": "/result/*/*",
    "response_total_path": "/pageHelp/total",
    "required_record_fields": ["ORG_BULLETIN_ID", "URL", "TITLE", "SSEDATE"],
    "allowed_pdf_hosts": ["www.sse.com.cn", "static.sse.com.cn"],
    "tested_at": "2026-08-14T00:00:00+08:00",
    "legal_scope": "noncommercial research sample only",
    "pdf_download_status": "source_anti_bot_blocked_in_test_environment",
    "notes": (
        "One low-frequency first-page smoke returned HTTP 200 JSONP with result as a "
        "one nested list per returned row and pageHelp metadata. This is a technical contract, "
        "not commercial reuse authorization. The official static PDF host returned a bot-denial "
        "HTML response during the same environment test, so strict PDF download remains "
        "fail-closed."
    ),
}

_JSONP_CONTENT_TYPES = frozenset(
    {"application/json", "application/javascript", "text/javascript", "text/plain"}
)
_SAFE_RESPONSE_HEADERS = frozenset({"cache-control", "content-type", "etag", "last-modified"})
_MAX_METADATA_BYTES = 10 * 1024 * 1024
_SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")


class SseQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    start_date: date
    end_date: date
    stock_type: Literal["all", "main", "star"] = "all"
    security_code: str = Field(default="", pattern=r"^(?:|[0-9]{6})$")
    title: str = Field(default="", max_length=80)
    bulletin_type: str = Field(default="", max_length=128)
    page_size: int = Field(default=25, ge=1, le=25)
    page_limit: int = Field(default=1, ge=1, le=100)

    @field_validator("end_date")
    @classmethod
    def end_not_before_start(cls, value: date, info: Any) -> date:
        start = info.data.get("start_date")
        if start is not None and value < start:
            raise ValueError("end_date must not precede start_date")
        return value

    def request_params(self, page_number: int) -> dict[str, str]:
        if page_number < 1:
            raise ValueError("SSE pages are one-based")
        stock_type = {"all": "", "main": "1", "star": "2"}[self.stock_type]
        return {
            "jsonCallBack": str(SSE_SOURCE_CONTRACT["callback"]),
            "isPagination": "true",
            "pageHelp.pageSize": str(self.page_size),
            "pageHelp.cacheSize": "1",
            "pageHelp.pageNo": str(page_number),
            "pageHelp.beginPage": str(page_number),
            "START_DATE": self.start_date.isoformat(),
            "END_DATE": self.end_date.isoformat(),
            "SECURITY_CODE": self.security_code,
            "TITLE": self.title,
            "BULLETIN_TYPE": self.bulletin_type,
            "stockType": stock_type,
        }


class SseDiscoveryResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    query: SseQuery
    records: tuple[SourceAnnouncement, ...]
    pages: tuple[SourcePage, ...]
    source_total: int | None
    stopped_reason: Literal["empty_page", "short_page", "source_total", "page_limit"]


class SseAdapter:
    """Synchronous SSE metadata adapter with an injected resilient executor."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        request_executor: RequestExecutor,
        user_agent: str,
        endpoint: str = str(SSE_SOURCE_CONTRACT["endpoint"]),
    ) -> None:
        if not user_agent.strip():
            raise ValueError("a stable, identifiable User-Agent is required")
        if client.headers.get("cookie"):
            raise ValueError("source client must not have a default Cookie header")
        client.cookies.clear()
        _validate_exact_endpoint(endpoint)
        self.client = client
        self.request_executor = request_executor
        self.user_agent = user_agent
        self.endpoint = endpoint

    def discover(self, query: SseQuery) -> SseDiscoveryResult:
        pages: list[SourcePage] = []
        records: list[SourceAnnouncement] = []
        source_total: int | None = None
        stopped_reason: Literal["empty_page", "short_page", "source_total", "page_limit"] = (
            "page_limit"
        )
        for page_number in range(1, query.page_limit + 1):
            page = self.fetch_page(query, page_number)
            pages.append(page)
            records.extend(page.records)
            if page.source_total is not None:
                source_total = page.source_total
            if not page.records:
                stopped_reason = "empty_page"
                break
            if source_total is not None and len(records) >= source_total:
                stopped_reason = "source_total"
                break
            if len(page.records) < query.page_size:
                stopped_reason = "short_page"
                break
        return SseDiscoveryResult(
            query=query,
            records=tuple(records),
            pages=tuple(pages),
            source_total=source_total,
            stopped_reason=stopped_reason,
        )

    def fetch_page(self, query: SseQuery, page_number: int) -> SourcePage:
        params = query.request_params(page_number)
        fingerprint = _request_fingerprint(self.endpoint, params)

        def send() -> httpx.Response:
            self.client.cookies.clear()
            return self.client.get(
                self.endpoint,
                params=params,
                headers={
                    "Accept": "application/javascript, application/json",
                    "Referer": str(SSE_SOURCE_CONTRACT["announcement_page"]),
                    "User-Agent": self.user_agent,
                },
                follow_redirects=False,
            )

        response = self.request_executor.execute(send)
        self.client.cookies.clear()
        body = response.content
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in _JSONP_CONTENT_TYPES:
            response.close()
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SSE response MIME is not allowlisted JSON/JSONP",
            )
        if len(body) > _MAX_METADATA_BYTES:
            response.close()
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SSE metadata response exceeds the byte budget",
            )
        raw = RawSourceResponse(
            status_code=response.status_code,
            url=str(response.request.url),
            request_fingerprint=fingerprint,
            response_headers=_safe_headers(response.headers),
            fetched_at=self.request_executor.clock.now(),
            body=body,
            body_sha256=hashlib.sha256(body).hexdigest(),
        )
        payload = _decode_jsonp(body)
        raw_records = _record_list(payload)
        page_help = payload.get("pageHelp")
        if not isinstance(page_help, dict):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SSE response is missing pageHelp",
            )
        source_total = _optional_nonnegative_int(page_help.get("total"), field="pageHelp.total")
        records = tuple(
            _map_record(record, query=query, page_number=page_number, record_index=index)
            for index, record in enumerate(raw_records)
        )
        return SourcePage(
            page_number=page_number,
            records=records,
            source_total=source_total,
            raw_response=raw,
            requested_source="sse",
            actual_source="sse",
            circuit_state=self.request_executor.circuit.state,
        )


def _validate_exact_endpoint(endpoint: str) -> None:
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower().rstrip(".") != "query.sse.com.cn"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/security/stock/queryCompanyBulletinNew.do"
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("SSE endpoint must be the exact allowlisted HTTPS/443 path")


def _request_fingerprint(endpoint: str, params: dict[str, str]) -> str:
    canonical = json.dumps(
        {"endpoint": endpoint, "method": "GET", "params": params},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _safe_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in _SAFE_RESPONSE_HEADERS
    }


def _decode_jsonp(body: bytes) -> dict[str, Any]:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE JSONP is not UTF-8"
        ) from exc
    callback = re.escape(str(SSE_SOURCE_CONTRACT["callback"]))
    match = re.fullmatch(rf"\s*{callback}\((.*)\)\s*;?\s*", text, flags=re.DOTALL)
    if match is None:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE response has an invalid JSONP wrapper"
        )
    try:
        payload: object = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE JSONP payload is not JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE JSONP root must be an object"
        )
    return payload


def _record_list(payload: dict[str, Any]) -> list[Any]:
    if "result" not in payload:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE response is missing result"
        )
    result = payload["result"]
    if not isinstance(result, list):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE result must be a list"
        )
    if not result:
        return []
    records: list[Any] = []
    for group in result:
        if not isinstance(group, list):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SSE result members must be nested record lists",
            )
        records.extend(group)
    return records


def _map_record(
    value: Any, *, query: SseQuery, page_number: int, record_index: int
) -> SourceAnnouncement:
    if not isinstance(value, dict):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"SSE record {record_index} is not an object"
        )
    required = tuple(SSE_SOURCE_CONTRACT["required_record_fields"])
    missing = [field for field in required if value.get(field) in (None, "")]
    if missing:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"SSE record {record_index} missing required fields: {','.join(missing)}",
        )
    raw_url = str(value["URL"]).strip()
    return SourceAnnouncement(
        source="sse",
        source_announcement_id=str(value["ORG_BULLETIN_ID"]).strip(),
        adjunct_url=raw_url,
        pdf_url=_pdf_url(raw_url),
        title=_clean_text(value.get("TITLE")),
        issuer_code=_optional_string(value.get("SECURITY_CODE")),
        issuer_name=_optional_string(value.get("SECURITY_NAME")),
        publish_at_utc=_published_at(value["SSEDATE"]),
        market="sh",
        category="unclassified",
        source_query_category=query.bulletin_type or "all_listed_company_announcements",
        raw_record_path=f"/pages/{page_number - 1}/body/result/0/{record_index}",
    )


def _pdf_url(value: str) -> str:
    # The official page defines ``staticBulletinUrl = "//static.sse.com.cn"`` and
    # prepends it to the relative URL returned by the query endpoint.
    candidate = urljoin("https://static.sse.com.cn/", value)
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme.lower() != "https"
        or host not in set(SSE_SOURCE_CONTRACT["allowed_pdf_hosts"])
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path.lower().endswith(".pdf")
    ):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSE PDF URL is outside the allowlist"
        )
    return candidate


def _clean_text(value: Any) -> str | None:
    text = _optional_string(value)
    if text is None:
        return None
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip() or None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _published_at(value: Any) -> datetime:
    try:
        parsed = date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SSEDATE must use YYYY-MM-DD"
        ) from exc
    return datetime.combine(parsed, time.min, tzinfo=_SHANGHAI).astimezone(UTC)


def _optional_nonnegative_int(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise SourceRequestError(ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} is invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} is not an integer"
        ) from exc
    if parsed < 0:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} must be nonnegative"
        )
    return parsed
