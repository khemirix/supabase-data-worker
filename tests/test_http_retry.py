import urllib.error

import pytest

from worker.http import HttpClient, HttpConnectionError, HttpResponse


class ScriptedHttp(HttpClient):
    def __init__(self, responses, **kwargs):
        super().__init__(**kwargs)
        self.responses = list(responses)
        self.calls = 0
        self.sleeps = []
        # The dataclass field shadows a subclass method, so rebind explicitly.
        self.sleep = self._record_sleep

    def _record_sleep(self, seconds):
        self.sleeps.append(seconds)

    def _once(self, method, url, headers, body, timeout):
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        value = self.responses[index]
        if isinstance(value, Exception):
            raise value
        return value


def response(status, text="{}", headers=None):
    return HttpResponse(status=status, headers=headers or {}, text=text)


def test_retries_429_then_succeeds():
    client = ScriptedHttp([response(429, headers={"retry-after": "0"}), response(200)], max_retries=2)
    result = client.request("GET", "https://example.test/x", context="test")
    assert result.status == 200
    assert client.calls == 2
    assert len(client.sleeps) == 1


def test_exhausted_retries_return_last_response():
    client = ScriptedHttp([response(503)], max_retries=2)
    result = client.request("GET", "https://example.test/x", context="test")
    assert result.status == 503
    assert client.calls == 3


def test_connection_error_after_retries_raises():
    client = ScriptedHttp([urllib.error.URLError("boom")], max_retries=1)
    with pytest.raises(HttpConnectionError):
        client.request("GET", "https://example.test/x", context="test")
    assert client.calls == 2


def test_400_is_not_retried():
    client = ScriptedHttp([response(400)], max_retries=3)
    result = client.request("GET", "https://example.test/x", context="test")
    assert result.status == 400
    assert client.calls == 1


def test_retry_after_is_honored_and_capped():
    client = ScriptedHttp([response(429, headers={"retry-after": "5"}), response(200)], max_retries=1, backoff_max=3)
    client.request("GET", "https://example.test/x", context="test")
    assert client.sleeps == [3.0]


def test_backoff_grows_without_retry_after():
    client = ScriptedHttp(
        [response(500), response(500), response(200)],
        max_retries=2,
        backoff_base=1.0,
        backoff_max=30.0,
        jitter=False,
    )
    client.request("GET", "https://example.test/x", context="test")
    assert client.sleeps == [1.0, 2.0]
