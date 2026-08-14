"""Deterministic offline replay adapter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse


class ReplayMissError(KeyError):
    pass


class ReplayLLMAdapter(LLMAdapter):
    def __init__(self, fixtures: Mapping[str, Mapping[str, Any]]) -> None:
        self._fixtures = {key: dict(value) for key, value in fixtures.items()}
        self._cache: dict[str, LLMResponse] = {}
        self.fixture_reads = 0

    def complete(self, request: LLMRequest) -> LLMResponse:
        fingerprint = request.fingerprint()
        if fingerprint in self._cache:
            return self._cache[fingerprint]
        try:
            payload = self._fixtures[fingerprint]
        except KeyError as exc:
            raise ReplayMissError(f"no replay fixture for request {fingerprint}") from exc
        self.fixture_reads += 1
        response = LLMResponse(
            request_fingerprint=fingerprint,
            payload=payload,
            provider="replay",
            exact_model_id=request.model,
            mode="replay",
        )
        self._cache[fingerprint] = response
        return response
