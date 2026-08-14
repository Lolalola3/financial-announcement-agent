"""Safe synchronous DeepSeek Chat Completions adapter.

The adapter deliberately exposes no tools to the model and never includes provider response
bodies, announcement text, prompts, or credentials in raised exceptions.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from app.adapters.llm.base import LLMAdapter, LLMRequest, LLMResponse
from app.adapters.llm.prompts import build_messages
from app.config import LLMSettings
from app.errors import ErrorCode

_ALLOWED_GENERATION_PARAMETERS: Final[frozenset[str]] = frozenset(
    {
        "frequency_penalty",
        "max_tokens",
        "presence_penalty",
        "seed",
        "temperature",
        "top_p",
        "thinking",
    }
)
_MAX_ATTEMPTS: Final[int] = 3
_MAX_RETRY_DELAY_SECONDS: Final[float] = 30.0


class DeepSeekError(RuntimeError):
    """Base class whose messages are safe to include in operational logs."""


class LiveContractBlockedError(DeepSeekError):
    pass


class DeepSeekAuthenticationError(DeepSeekError):
    pass


class DeepSeekRequestError(DeepSeekError):
    pass


class DeepSeekTransportError(DeepSeekError):
    pass


class DeepSeekContractError(DeepSeekError):
    pass


class DeepSeekLLMAdapter(LLMAdapter):
    """Tool-free DeepSeek adapter with an explicit first-contract escape hatch.

    ``allow_unvalidated_model`` exists solely so an operator can run the explicit LIVE
    contract test that freezes an exact provider/model profile. Normal application code must
    leave it false and set ``settings.exact_model_validated`` only after that test succeeds.
    """

    def __init__(
        self,
        settings: LLMSettings,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        allow_unvalidated_model: bool = False,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._allow_unvalidated_model = allow_unvalidated_model
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> DeepSeekLLMAdapter:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def complete(self, request: LLMRequest) -> LLMResponse:
        self._validate_configuration(request)
        api_key = os.environ.get(self.settings.api_key_env)
        if not api_key:
            raise DeepSeekAuthenticationError("DeepSeek credential environment variable is missing")

        endpoint = self._endpoint()
        body = self._request_body(request)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        response_body = self._post_with_retry(endpoint, headers=headers, body=body)
        payload, exact_model_id, input_tokens, output_tokens = self._parse_response(response_body)
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return LLMResponse(
            request_fingerprint=request.fingerprint(),
            payload=payload,
            provider="deepseek",
            exact_model_id=exact_model_id,
            mode="live",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

    def _validate_configuration(self, request: LLMRequest) -> None:
        if not self.settings.exact_model_validated and not self._allow_unvalidated_model:
            raise LiveContractBlockedError(
                f"{ErrorCode.LLM_CONTRACT_BLOCKED}: exact DeepSeek model contract is not validated"
            )
        if request.model != self.settings.model:
            raise DeepSeekContractError(
                "DeepSeek request model does not match configured exact model"
            )
        if self._client.follow_redirects:
            raise DeepSeekRequestError("DeepSeek client must not follow redirects")

    def _endpoint(self) -> str:
        base_url = str(self.settings.base_url).rstrip("/")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "api.deepseek.com"
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise DeepSeekRequestError("DeepSeek base URL must be the official HTTPS API host")
        if self.settings.chat_path != "/chat/completions":
            raise DeepSeekRequestError("DeepSeek chat path is not allowlisted")
        return f"{base_url}{self.settings.chat_path}"

    def _request_body(self, request: LLMRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": build_messages(request),
            "response_format": {"type": "json_object"},
            "stream": False,
            "thinking": {"type": self.settings.thinking},
            "max_tokens": self.settings.max_output_tokens,
        }
        body.update(
            {
                key: value
                for key, value in request.generation_config.items()
                if key in _ALLOWED_GENERATION_PARAMETERS and value is not None
            }
        )
        requested_max_tokens = body.get("max_tokens")
        if (
            type(requested_max_tokens) is not int
            or requested_max_tokens < 1
            or requested_max_tokens > self.settings.max_output_tokens
        ):
            raise DeepSeekRequestError("DeepSeek max_tokens exceeds the configured output budget")
        thinking = body.get("thinking")
        if thinking is not None and thinking not in (
            {"type": "enabled"},
            {"type": "disabled"},
        ):
            raise DeepSeekRequestError("DeepSeek thinking parameter is invalid")
        return body

    def _post_with_retry(
        self,
        endpoint: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
    ) -> bytes:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                with self._client.stream("POST", endpoint, headers=headers, json=body) as response:
                    if response.status_code == 429 or 500 <= response.status_code <= 599:
                        if attempt + 1 == _MAX_ATTEMPTS:
                            raise DeepSeekTransportError(
                                f"DeepSeek retryable HTTP status {response.status_code} exhausted"
                            )
                        self._sleep(self._retry_delay(attempt, response.headers.get("Retry-After")))
                        continue
                    if response.status_code in {401, 403}:
                        raise DeepSeekAuthenticationError(
                            "DeepSeek authentication failed with HTTP status "
                            f"{response.status_code}"
                        )
                    if 400 <= response.status_code <= 499:
                        raise DeepSeekRequestError(
                            f"DeepSeek request rejected with HTTP status {response.status_code}"
                        )
                    if response.status_code < 200 or response.status_code >= 300:
                        raise DeepSeekTransportError(
                            f"DeepSeek returned unexpected HTTP status {response.status_code}"
                        )
                    chunks: list[bytes] = []
                    received = 0
                    for chunk in response.iter_bytes():
                        received += len(chunk)
                        if received > self.settings.max_response_bytes:
                            raise DeepSeekContractError(
                                "DeepSeek response exceeds the configured byte budget"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
            except DeepSeekError:
                raise
            except httpx.HTTPError:
                if attempt + 1 == _MAX_ATTEMPTS:
                    raise DeepSeekTransportError(
                        "DeepSeek network request failed after limited retries"
                    ) from None
                self._sleep(self._retry_delay(attempt, None))
        raise AssertionError("retry loop must return or raise")

    @staticmethod
    def _retry_delay(attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    delay = (parsed - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = 0.0
            if delay > 0:
                return min(delay, _MAX_RETRY_DELAY_SECONDS)
        return min(float(2**attempt), _MAX_RETRY_DELAY_SECONDS)

    @staticmethod
    def _parse_response(response_body: bytes) -> tuple[dict[str, Any], str, int, int]:
        try:
            envelope: object = json.loads(response_body)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            raise DeepSeekContractError(
                f"{ErrorCode.LLM_INVALID_JSON}: provider envelope is not JSON"
            ) from None
        if not isinstance(envelope, dict):
            raise DeepSeekContractError("DeepSeek response envelope must be a JSON object")

        choices = envelope.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise DeepSeekContractError("DeepSeek response choices are missing or malformed")
        choice = choices[0]
        finish_reason = choice.get("finish_reason")
        if finish_reason != "stop":
            reason = "truncated" if finish_reason == "length" else "not completed"
            raise DeepSeekContractError(f"DeepSeek response was {reason}")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise DeepSeekContractError("DeepSeek response message is missing or malformed")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise DeepSeekContractError("DeepSeek response content is empty or malformed")
        if "```" in content:
            raise DeepSeekContractError("DeepSeek response contains a forbidden Markdown fence")
        try:
            parsed_content: object = json.loads(content)
        except json.JSONDecodeError:
            raise DeepSeekContractError(
                f"{ErrorCode.LLM_INVALID_JSON}: model content is not JSON"
            ) from None
        if not isinstance(parsed_content, dict):
            raise DeepSeekContractError("DeepSeek model content must be a JSON object")

        exact_model_id = envelope.get("model")
        if not isinstance(exact_model_id, str) or not exact_model_id.strip():
            raise DeepSeekContractError("DeepSeek response model identifier is missing")
        usage = envelope.get("usage")
        if not isinstance(usage, dict):
            raise DeepSeekContractError("DeepSeek response usage is missing or malformed")
        input_tokens = usage.get("prompt_tokens")
        output_tokens = usage.get("completion_tokens")
        if (
            type(input_tokens) is not int
            or input_tokens < 0
            or type(output_tokens) is not int
            or output_tokens < 0
        ):
            raise DeepSeekContractError("DeepSeek token usage is missing or malformed")
        return parsed_content, exact_model_id, input_tokens, output_tokens
