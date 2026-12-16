"""Small HTTP client with timeouts, bounded retries, and backoff.

Uses only urllib from the standard library. The client never logs headers
or raw query strings; callers pass a redacted context label.
"""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from .config import redact_url

DEFAULT_RETRY_STATUSES = (408, 425, 429, 500, 502, 503, 504)


class HttpConnectionError(RuntimeError):
    """Network failure after all retries were exhausted."""


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]
    text: str

    def json(self) -> Any:
        if not self.text:
            return None
        return json.loads(self.text)


@dataclass
class HttpClient:
    timeout: float = 20.0
    max_retries: int = 4
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    jitter: bool = True
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("worker.http"))
    sleep: Any = time.sleep
    random_fn: Any = random.random

    def _delay(self, attempt: int, retry_after: Optional[str]) -> float:
        if retry_after:
            try:
                seconds = float(retry_after)
                return max(0.0, min(self.backoff_max, seconds))
            except (TypeError, ValueError):
                pass
        delay = min(self.backoff_max, self.backoff_base * (2 ** attempt))
        if self.jitter:
            delay += self.random_fn() * min(1.0, self.backoff_base)
        return delay

    def _once(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]],
        body: Optional[bytes],
        timeout: Optional[float],
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=body, method=method)
        for name, value in (headers or {}).items():
            request.add_header(name, value)

        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                text = raw.decode("utf-8", errors="replace") if raw else ""
                return HttpResponse(
                    status=response.status,
                    headers={k.lower(): v for k, v in response.headers.items()},
                    text=text,
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace") if raw else ""
            return HttpResponse(
                status=exc.code,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                text=text,
            )

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Any = None,
        timeout: Optional[float] = None,
        retry_statuses: tuple[int, ...] = DEFAULT_RETRY_STATUSES,
        context: str = "",
    ) -> HttpResponse:
        body: Optional[bytes] = None
        request_headers = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")

        attempts = self.max_retries + 1
        safe_url = redact_url(url)
        label = context or safe_url

        for attempt in range(attempts):
            try:
                response = self._once(method, url, request_headers, body, timeout)
            except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as exc:
                if attempt < attempts - 1:
                    delay = self._delay(attempt, None)
                    self.logger.warning(
                        "http_retry",
                        extra={"event": "http_retry", "context": label, "attempt": attempt + 1,
                               "error": type(exc).__name__, "delay_s": round(delay, 2)},
                    )
                    self.sleep(delay)
                    continue
                raise HttpConnectionError(f"{label}: {type(exc).__name__}") from exc

            if response.status in retry_statuses and attempt < attempts - 1:
                retry_after = response.headers.get("retry-after")
                delay = self._delay(attempt, retry_after)
                self.logger.warning(
                    "http_retry",
                    extra={"event": "http_retry", "context": label, "attempt": attempt + 1,
                           "status": response.status, "delay_s": round(delay, 2)},
                )
                self.sleep(delay)
                continue

            return response

        raise HttpConnectionError(f"{label}: retries exhausted")
