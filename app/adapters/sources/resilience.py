"""Small synchronous resilience primitives with injectable time.

Tests inject a manual clock, so retry and rate-limit scenarios never perform a
real sleep.  No proxy rotation, TLS bypass, or identity rotation is implemented.
"""

from __future__ import annotations

import email.utils
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

import httpx

from app.errors import ErrorCode


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


class SourceRequestError(RuntimeError):
    """Machine-readable source failure without response bodies or secrets."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class TokenBucket:
    rate: float
    capacity: int
    clock: Clock
    tokens: float | None = None
    updated_at: float | None = None

    def __post_init__(self) -> None:
        if self.rate <= 0 or self.capacity < 1:
            raise ValueError("token bucket rate and capacity must be positive")
        if self.tokens is None:
            self.tokens = float(self.capacity)
        if self.updated_at is None:
            self.updated_at = self.clock.monotonic()

    def acquire(self) -> None:
        assert self.tokens is not None
        assert self.updated_at is not None
        now = self.clock.monotonic()
        self.tokens = min(float(self.capacity), self.tokens + (now - self.updated_at) * self.rate)
        self.updated_at = now
        if self.tokens < 1.0:
            wait = (1.0 - self.tokens) / self.rate
            self.clock.sleep(wait)
            self.updated_at = self.clock.monotonic()
            self.tokens = min(float(self.capacity), self.tokens + wait * self.rate)
        self.tokens -= 1.0


@dataclass
class CircuitBreaker:
    failure_threshold: int
    cooldown_seconds: float
    clock: Clock
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float | None = None
    half_open_in_flight: bool = False

    def before_request(self) -> CircuitState:
        if self.state is CircuitState.OPEN:
            assert self.opened_at is not None
            if self.clock.monotonic() - self.opened_at < self.cooldown_seconds:
                raise SourceRequestError(
                    ErrorCode.SOURCE_CIRCUIT_OPEN,
                    "source circuit is open",
                )
            self.state = CircuitState.HALF_OPEN
            self.half_open_in_flight = False
        if self.state is CircuitState.HALF_OPEN:
            if self.half_open_in_flight:
                raise SourceRequestError(
                    ErrorCode.SOURCE_CIRCUIT_OPEN,
                    "source circuit half-open probe already in flight",
                )
            self.half_open_in_flight = True
        return self.state

    def record_success(self) -> None:
        self.state = CircuitState.CLOSED
        self.consecutive_failures = 0
        self.opened_at = None
        self.half_open_in_flight = False

    def record_failure(self) -> None:
        self.half_open_in_flight = False
        self.consecutive_failures += 1
        if (
            self.state is CircuitState.HALF_OPEN
            or self.consecutive_failures >= self.failure_threshold
        ):
            self.state = CircuitState.OPEN
            self.opened_at = self.clock.monotonic()


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    jitter_ratio: float = 0.2


def _retry_after_seconds(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, (parsed - now).total_seconds())


class RequestExecutor:
    """Apply per-host limiting, finite retries, and a circuit breaker."""

    RETRYABLE_STATUSES = frozenset({403, 408, 425, 429, 500, 502, 503, 504})

    def __init__(
        self,
        *,
        limiter: TokenBucket,
        circuit: CircuitBreaker,
        retry_policy: RetryPolicy,
        clock: Clock,
        random_value: Callable[[], float] | None = None,
    ) -> None:
        self.limiter = limiter
        self.circuit = circuit
        self.retry_policy = retry_policy
        self.clock = clock
        self._random_value = random_value or random.random

    def execute(self, request: Callable[[], httpx.Response]) -> httpx.Response:
        last_status: int | None = None
        for attempt in range(self.retry_policy.max_retries + 1):
            self.circuit.before_request()
            self.limiter.acquire()
            try:
                response = request()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                self.circuit.record_failure()
                if attempt >= self.retry_policy.max_retries:
                    raise SourceRequestError("SOURCE_TIMEOUT", "source request timed out") from exc
                self._sleep_for_retry(attempt, None)
                continue

            last_status = response.status_code
            if response.status_code in self.RETRYABLE_STATUSES:
                self.circuit.record_failure()
                if attempt >= self.retry_policy.max_retries:
                    code = (
                        ErrorCode.SOURCE_RATE_LIMITED
                        if response.status_code in {403, 429}
                        else "SOURCE_RETRY_EXHAUSTED"
                    )
                    response.close()
                    raise SourceRequestError(
                        code,
                        f"source returned retryable HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                retry_after = response.headers.get("retry-after")
                response.close()
                self._sleep_for_retry(attempt, retry_after)
                continue

            if response.status_code >= 400:
                self.circuit.record_failure()
                response.close()
                raise SourceRequestError(
                    "SOURCE_HTTP_ERROR",
                    f"source returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )

            self.circuit.record_success()
            return response

        raise SourceRequestError(
            "SOURCE_RETRY_EXHAUSTED",
            "source retry budget exhausted",
            status_code=last_status,
        )

    def _sleep_for_retry(self, attempt: int, retry_after: str | None) -> None:
        requested = _retry_after_seconds(retry_after, self.clock.now())
        if requested is not None:
            self.clock.sleep(requested)
        else:
            base = min(
                self.retry_policy.max_delay_seconds,
                self.retry_policy.base_delay_seconds * (2**attempt),
            )
            centered_jitter = (self._random_value() * 2.0) - 1.0
            requested = base * (1.0 + self.retry_policy.jitter_ratio * centered_jitter)
            self.clock.sleep(max(0.0, min(requested, self.retry_policy.max_delay_seconds)))
