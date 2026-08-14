"""Small localhost-only client used by the optional Streamlit demo.

The UI deliberately has no database, source adapter, or LLM imports.  Every
piece of displayed state comes from the typed read-only FastAPI surface.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_API_URL = "http://127.0.0.1:8000"
QueryScalar = str | int | float | bool | None


def validate_local_api_url(value: str) -> str:
    """Return a normalized loopback API URL or fail closed."""

    candidate = value.strip().rstrip("/")
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("API URL must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("API URL must not contain credentials")
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("API URL must not contain a path, query, or fragment")
    host = parsed.hostname
    if host is None:
        raise ValueError("API URL must contain a host")
    if host.casefold() != "localhost":
        try:
            address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("API URL must use localhost or a loopback IP") from exc
        if not address.is_loopback:
            raise ValueError("API URL must use a loopback host")
    return candidate


class LocalAPIClient:
    """Typed-enough client wrapper with bounded responses and no environment proxy."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        resolved = base_url or os.environ.get("ANNOUNCEMENT_AGENT_API_URL", DEFAULT_API_URL)
        self.base_url = validate_local_api_url(resolved)
        self._client = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=httpx.Timeout(timeout_seconds),
            trust_env=False,
            follow_redirects=False,
            headers={"Accept": "application/json"},
        )

    def __enter__(self) -> LocalAPIClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _query_params(values: Mapping[str, object]) -> dict[str, str | int | float | bool]:
        params: dict[str, str | int | float | bool] = {}
        for key, value in values.items():
            if value is None or value == "":
                continue
            if not isinstance(value, (str, int, float, bool)):
                raise TypeError(f"unsupported query parameter type for {key}")
            params[key] = value
        return params

    def _get(
        self,
        path: str,
        params: Mapping[str, QueryScalar] | None = None,
    ) -> Any:
        response = self._client.get(path, params=params)
        response.raise_for_status()
        if int(response.headers.get("content-length", "0") or 0) > 5_000_000:
            raise RuntimeError("API response exceeds the UI safety limit")
        return response.json()

    def health(self) -> dict[str, Any]:
        return dict(self._get("/health"))

    def announcements(self, **filters: object) -> dict[str, Any]:
        params = self._query_params(filters)
        return dict(self._get("/announcements", params))

    def announcement(self, analysis_id: str) -> dict[str, Any]:
        return dict(self._get(f"/announcements/{analysis_id}"))

    def page(self, version_id: str, page_number: int) -> dict[str, Any]:
        return dict(self._get(f"/pages/{version_id}/{page_number}"))

    def runs(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._get("/runs", {"status": status, "limit": limit}))

    def model_stats(self) -> dict[str, Any]:
        return dict(self._get("/model-stats"))

    def reviews(self, *, status: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        return list(self._get("/reviews", {"status": status, "limit": limit}))

    def search(self, query: str, **filters: object) -> dict[str, Any]:
        params = {"query": query, **self._query_params(filters)}
        return dict(self._get("/retrieval/search", params))

    def ask(self, question: str, **filters: object) -> dict[str, Any]:
        params = {"question": question, **self._query_params(filters)}
        return dict(self._get("/retrieval/ask", params))
