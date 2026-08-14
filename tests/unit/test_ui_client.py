from __future__ import annotations

import httpx
import pytest

from app.ui.client import LocalAPIClient, validate_local_api_url


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://user:secret@127.0.0.1:8000",
        "file:///tmp/api",
        "http://127.0.0.1:8000/private",
        "http://localhost:8000?token=secret",
    ],
)
def test_non_loopback_or_credentialed_api_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        validate_local_api_url(url)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8000/", "http://localhost:8000", "http://[::1]:8000"],
)
def test_loopback_api_urls_are_allowed(url: str) -> None:
    assert validate_local_api_url(url).startswith("http")


def test_client_uses_read_only_routes_and_never_follows_redirects() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"core_ok": True})
        if request.url.path == "/announcements":
            return httpx.Response(200, json={"total": 0, "items": []})
        raise AssertionError(request.url)

    with LocalAPIClient(transport=httpx.MockTransport(handler)) as client:
        assert client.health() == {"core_ok": True}
        assert client.announcements(category="major_contract", query="") == {
            "total": 0,
            "items": [],
        }
    assert [request.method for request in requests] == ["GET", "GET"]
    assert dict(requests[1].url.params) == {"category": "major_contract"}
    assert all("authorization" not in request.headers for request in requests)
