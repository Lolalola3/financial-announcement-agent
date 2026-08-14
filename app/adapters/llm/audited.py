"""Idempotent, append-only audit wrapper for provider-neutral LLM calls."""

from __future__ import annotations

from pathlib import Path

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.storage.repository import Repository


class AuditedCachedLLMAdapter(LLMAdapter):
    def __init__(
        self,
        delegate: LLMAdapter,
        *,
        repository: Repository,
        data_dir: Path,
    ) -> None:
        self.delegate = delegate
        self.repository = repository
        self.data_dir = data_dir
        self.provider_calls = 0
        self.cache_hits = 0
        self.request_fingerprints: list[str] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.request_fingerprints.append(request.fingerprint())
        cached = self.repository.get_model_generation(request, data_dir=self.data_dir)
        if cached is not None:
            self.cache_hits += 1
            return cached
        response = self.delegate.complete(request)
        self.provider_calls += 1
        return self.repository.persist_model_generation(
            request,
            response,
            data_dir=self.data_dir,
        )
