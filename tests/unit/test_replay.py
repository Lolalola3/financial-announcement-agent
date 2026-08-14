from __future__ import annotations

import pytest

from app.adapters.llm.base import LLMRequest
from app.adapters.llm.replay import ReplayLLMAdapter, ReplayMissError


def _request(**overrides: object) -> LLMRequest:
    data: dict[str, object] = {
        "stage": "extract",
        "document_text": "公开公告正文",
        "prompt_version": "extract.v1",
        "schema_version": "extraction.v1",
        "model": "fixture-model-v1",
        "generation_config": {"temperature": 0, "top_p": 1.0},
        "allowed_evidence_ids": ("evidence-1",),
        "failed_fields": (),
    }
    data.update(overrides)
    return LLMRequest.model_validate(data)


def test_request_fingerprint_is_canonical_for_mapping_order() -> None:
    first = _request(generation_config={"temperature": 0, "top_p": 1.0})
    second = _request(generation_config={"top_p": 1.0, "temperature": 0})

    assert first.fingerprint() == second.fingerprint()


@pytest.mark.parametrize(
    "changed_input",
    [
        {"document_text": "另一份公开公告正文"},
        {"prompt_version": "extract.v2"},
        {"schema_version": "extraction.v2"},
        {"model": "fixture-model-v2"},
        {"generation_config": {"temperature": 0.1, "top_p": 1.0}},
    ],
)
def test_request_fingerprint_covers_every_cache_identity_dimension(
    changed_input: dict[str, object],
) -> None:
    assert _request().fingerprint() != _request(**changed_input).fingerprint()


def test_replay_adapter_caches_identical_request_without_second_fixture_read() -> None:
    request = _request()
    fingerprint = request.fingerprint()
    adapter = ReplayLLMAdapter(
        {fingerprint: {"predicted_category": "earnings_forecast", "payload": {}}}
    )

    first = adapter.complete(request)
    second = adapter.complete(request)

    assert first == second
    assert adapter.fixture_reads == 1
    assert first.request_fingerprint == fingerprint
    assert first.mode == "replay"
    assert first.provider == "replay"
    assert first.exact_model_id == request.model


def test_replay_miss_fails_closed_without_echoing_document_text() -> None:
    request = _request(document_text="不应出现在异常中的公告全文")
    adapter = ReplayLLMAdapter({})

    with pytest.raises(ReplayMissError) as exc_info:
        adapter.complete(request)

    message = str(exc_info.value)
    assert request.fingerprint() in message
    assert request.document_text not in message
