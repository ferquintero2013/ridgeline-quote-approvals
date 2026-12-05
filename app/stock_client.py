"""HTTP client for Ridgeline's read-only stock API (see data/stock_api.md).

Reliability policy:
- Every request has a timeout.
- Only transient failures are retried: 429/502/503/504, timeouts and connection errors.
  A 400/404 or a malformed body is not retried; trying again would not change the answer.
- Exponential backoff with jitter between attempts. A server-provided
  `retry_after_seconds` (or a Retry-After header) is honoured as the minimum wait.
- A cap on total waiting, so a dead API can't stall quote processing.
- When retries run out, the parts come back as `unavailable`. The caller flags them
  "stock unavailable after retries". Stock is never guessed and the quote is never blocked.

Parts are requested through the batch endpoint in chunks of at most 50 (the API limit).
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterable

import httpx

from app.clock import parse_timestamp

log = logging.getLogger(__name__)

BATCH_LIMIT = 50
RETRYABLE_STATUS = {429, 502, 503, 504}


@dataclass(frozen=True)
class StockReading:
    part_number: str
    warehouses: dict[str, int]
    as_of: datetime

    @property
    def total(self) -> int:
        return sum(self.warehouses.values())

    @property
    def best_warehouse(self) -> tuple[str, int] | None:
        if not self.warehouses:
            return None
        return max(self.warehouses.items(), key=lambda kv: kv[1])


@dataclass
class StockResult:
    readings: dict[str, StockReading] = field(default_factory=dict)
    not_found: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)  # retries exhausted or bad response
    attempts: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, other: "StockResult") -> None:
        self.readings.update(other.readings)
        self.not_found |= other.not_found
        self.unavailable |= other.unavailable
        self.attempts += other.attempts
        self.errors += other.errors


@dataclass(frozen=True)
class RetryPolicy:
    timeout_seconds: float = 2.0
    max_attempts: int = 4
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 4.0
    max_total_wait_seconds: float = 10.0


class _Transient(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class _Permanent(Exception):
    pass


class StockClient:
    def __init__(self, base_url: str, policy: RetryPolicy | None = None, *,
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 jitter: Callable[[], float] = random.random):
        self.policy = policy or RetryPolicy()
        self._client = httpx.Client(base_url=base_url.rstrip("/"),
                                    timeout=self.policy.timeout_seconds, transport=transport)
        self._sleep = sleep
        self._jitter = jitter

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "StockClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- public -----------------------------------------------------------------

    def get_stock(self, part_numbers: Iterable[str]) -> StockResult:
        parts = list(dict.fromkeys(p for p in part_numbers if p))  # dedupe, keep order
        result = StockResult()
        for i in range(0, len(parts), BATCH_LIMIT):
            result.merge(self._get_chunk(parts[i:i + BATCH_LIMIT]))
        return result

    # -- internals --------------------------------------------------------------

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        p = self.policy
        delay = min(p.backoff_max_seconds, p.backoff_base_seconds * 2 ** (attempt - 1))
        delay *= 0.5 + self._jitter() / 2  # "equal jitter": between 50% and 100% of the step
        if retry_after is not None:
            delay = max(delay, retry_after)
        return delay

    def _get_chunk(self, parts: list[str]) -> StockResult:
        result = StockResult()
        waited = 0.0
        for attempt in range(1, self.policy.max_attempts + 1):
            result.attempts += 1
            try:
                return self._parse(parts, self._request(parts), result)
            except _Permanent as exc:
                result.errors.append(str(exc))
                log.warning("stock API permanent error for %d parts: %s", len(parts), exc)
                break
            except _Transient as exc:
                result.errors.append(f"attempt {attempt}: {exc}")
                if attempt == self.policy.max_attempts:
                    break
                delay = self._backoff(attempt, exc.retry_after)
                if waited + delay > self.policy.max_total_wait_seconds:
                    log.warning("stock API retry budget exhausted after %d attempts", attempt)
                    break
                log.info("stock API attempt %d failed (%s); retrying in %.2fs", attempt, exc, delay)
                self._sleep(delay)
                waited += delay
        result.unavailable |= set(parts)
        log.warning("stock unavailable for %d parts after %d attempts", len(parts), result.attempts)
        return result

    def _request(self, parts: list[str]) -> httpx.Response:
        try:
            response = self._client.get("/v1/stock", params={"part_numbers": ",".join(parts)})
        except httpx.TimeoutException as exc:
            raise _Transient(f"timeout: {exc.__class__.__name__}") from exc
        except httpx.TransportError as exc:
            raise _Transient(f"connection error: {exc.__class__.__name__}") from exc

        if response.status_code in RETRYABLE_STATUS:
            raise _Transient(f"HTTP {response.status_code}", _retry_after(response))
        if response.status_code != 200:
            raise _Permanent(f"HTTP {response.status_code}: {response.text[:200]}")
        return response

    @staticmethod
    def _parse(parts: list[str], response: httpx.Response, result: StockResult) -> StockResult:
        try:
            body = response.json()
            readings = {
                item["part_number"]: StockReading(
                    part_number=item["part_number"],
                    warehouses={k: int(v) for k, v in item["warehouses"].items()},
                    as_of=parse_timestamp(item["as_of"]),
                )
                for item in body.get("items", [])
            }
            not_found = set(body.get("not_found", []))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise _Permanent(f"malformed stock response: {exc}") from exc

        requested = set(parts)
        result.readings.update({k: v for k, v in readings.items() if k in requested})
        result.not_found |= not_found & requested
        # A part the API neither returned nor reported missing is unknown, not "not found".
        result.unavailable |= requested - set(result.readings) - result.not_found
        return result


def _retry_after(response: httpx.Response) -> float | None:
    try:
        value = response.json().get("retry_after_seconds")
        if value is not None:
            return float(value)
    except (ValueError, AttributeError):
        pass
    header = response.headers.get("Retry-After")
    try:
        return float(header) if header else None
    except ValueError:
        return None
