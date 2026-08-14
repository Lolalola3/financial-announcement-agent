from __future__ import annotations

import logging

from app.logging_config import JsonFormatter, sanitize_fields, sanitize_message


def test_logs_redact_secrets_prompt_and_full_text() -> None:
    sanitized = sanitize_fields(
        {
            "trace_id": "trace-1",
            "authorization": "Bearer secret",
            "cookie": "session=secret",
            "api_key": "secret",
            "raw_prompt": "do not log",
            "document_text": "full announcement",
        }
    )
    assert sanitized["trace_id"] == "trace-1"
    assert {value for key, value in sanitized.items() if key != "trace_id"} == {"[REDACTED]"}
    nested = sanitize_fields({"metadata": {"cookie": "nested-secret"}})
    assert nested["metadata"] == {"cookie": "[REDACTED]"}


def test_formatter_redacts_secrets_even_in_free_message() -> None:
    assert "secret" not in sanitize_message("Authorization: Bearer secret")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="cookie=session-secret api_key=abc123",
        args=(),
        exc_info=None,
    )
    rendered = JsonFormatter().format(record)
    assert "session-secret" not in rendered
    assert "abc123" not in rendered
