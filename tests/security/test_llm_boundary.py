from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.adapters.llm.base import LLMResponse


def test_llm_cannot_supply_final_score_fields() -> None:
    with pytest.raises(ValidationError):
        LLMResponse(
            request_fingerprint="a" * 64,
            payload={"importance": 100},
            provider="replay",
            exact_model_id="fixture",
            mode="replay",
        )
