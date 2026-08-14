from __future__ import annotations

import os

import pytest

from app.adapters.llm.base import LLMRequest
from app.adapters.llm.deepseek import DeepSeekLLMAdapter, LiveContractBlockedError
from app.config import LLMSettings


def _request(model: str) -> LLMRequest:
    return LLMRequest(
        stage="classify",
        document_text="Public contract fixture: earnings forecast announcement.",
        prompt_version="classify.contract.v1",
        schema_version="extraction.v1",
        model=model,
        generation_config={"temperature": 0, "max_tokens": 1024},
    )


def test_live_adapter_fails_closed_without_frozen_contract() -> None:
    settings = LLMSettings()
    adapter = DeepSeekLLMAdapter(settings)
    with pytest.raises(LiveContractBlockedError, match="LLM_CONTRACT_BLOCKED"):
        adapter.complete(_request(settings.model))


@pytest.mark.live_llm
def test_exact_deepseek_chat_completions_contract() -> None:
    if os.environ.get("ANNOUNCEMENT_AGENT_RUN_LIVE_LLM") != "1":
        pytest.skip("LIVE LLM contract is explicitly disabled")
    if not os.environ.get("DEEPSEEK_API_KEY"):
        pytest.skip("DEEPSEEK_API_KEY is not available")

    default_settings = LLMSettings()
    settings = default_settings.model_copy(
        update={"model": os.environ.get("DEEPSEEK_MODEL", default_settings.model)}
    )
    with DeepSeekLLMAdapter(settings, allow_unvalidated_model=True) as adapter:
        response = adapter.complete(_request(settings.model))

    assert response.mode == "live"
    assert response.provider == "deepseek"
    assert response.payload
    assert response.exact_model_id == settings.model
    assert response.input_tokens is not None and response.input_tokens > 0
    assert response.output_tokens is not None and response.output_tokens > 0
    assert response.raw_artifact_ref is None
    assert set(response.payload) == {
        "predicted_category",
        "confidence",
        "evidence_anchors",
    }
