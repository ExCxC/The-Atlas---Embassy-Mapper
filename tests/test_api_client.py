import io
import threading
import time
import xml.etree.ElementTree as ET

import pytest
import requests

from embassy_api.client import (
    NationStatesClient,
    NationStatesConfigError,
    NationStatesHTTPError,
    NationStatesMalformedXMLError,
    NationStatesNetworkError,
    NationStatesNotModified,
    NationStatesRetryAfterError,
    RateLimiter,
    RetryPolicy,
    Settings,
    parse_retry_after,
)


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None, url="https://example.test"):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.url = url
        self.text = content.decode("utf-8", errors="replace")


class FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, headers=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "headers": dict(headers or {}),
                "timeout": timeout,
            }
        )
        next_item = self._responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def make_settings(**overrides):
    base = dict(
        user_agent="EmbassyExplorer/2.0 (contact: https://example.com/contact)",
        timeout_seconds=5.0,
        max_retries=2,
        request_interval_seconds=0.0,
        backoff_seconds=0.1,
        max_backoff_seconds=1.0,
        dump_url="https://www.nationstates.net/pages/regions.xml.gz",
        api_endpoint="https://www.nationstates.net/cgi-bin/api.cgi",
    )
    base.update(overrides)
    return Settings(**base)


def test_missing_user_agent_disables_refresh_without_breaking_settings_load():
    settings = Settings(user_agent=None)
    assert settings.refresh_enabled is False
    with pytest.raises(NationStatesConfigError):
        settings.require_refresh()


def test_placeholder_user_agent_is_rejected_for_live_client():
    settings = make_settings(user_agent="EmbassyMapper/1.0 (Contact: example@example.com)")
    with pytest.raises(NationStatesConfigError):
        NationStatesClient(settings=settings, session=FakeSession([]))


def test_client_sends_user_agent_and_parses_xml():
    session = FakeSession(
        [FakeResponse(200, b"<REGIONS><REGION>a</REGION></REGIONS>", {"Content-Type": "text/xml"})]
    )
    client = NationStatesClient(settings=make_settings(), session=session)

    root = client.get_xml("https://www.nationstates.net/cgi-bin/api.cgi", params={"q": "regions"})

    assert root.tag == "REGIONS"
    assert session.calls[0]["headers"]["User-Agent"].startswith("EmbassyExplorer/2.0")
    assert session.calls[0]["params"] == {"q": "regions"}


def test_malformed_xml_raises_and_is_not_treated_as_empty_data():
    session = FakeSession([FakeResponse(200, b"<REGIONS><REGION>oops")])
    client = NationStatesClient(settings=make_settings(), session=session)

    with pytest.raises(NationStatesMalformedXMLError):
        client.get_xml("https://www.nationstates.net/cgi-bin/api.cgi")


def test_403_is_non_retryable():
    session = FakeSession(
        [
            FakeResponse(403, b"forbidden"),
            FakeResponse(200, b"<REGIONS></REGIONS>"),
        ]
    )
    clock = FakeClock()
    client = NationStatesClient(
        settings=make_settings(),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep),
        retry_policy=RetryPolicy(max_retries=3, backoff_seconds=0.1, max_backoff_seconds=1.0),
        sleep_func=clock.sleep,
    )

    with pytest.raises(NationStatesHTTPError) as exc:
        client.get_bytes("https://example.test/dump.gz")

    assert exc.value.status_code == 403
    assert len(session.calls) == 1
    assert clock.sleeps == []


def test_429_honors_retry_after_and_pauses_shared_limiter():
    clock = FakeClock()
    limiter = RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep)
    session = FakeSession(
        [
            FakeResponse(429, b"slow down", {"Retry-After": "2"}),
            FakeResponse(200, b"<REGIONS api_version=\"13\"></REGIONS>"),
        ]
    )
    client = NationStatesClient(
        settings=make_settings(),
        session=session,
        rate_limiter=limiter,
        retry_policy=RetryPolicy(max_retries=2, backoff_seconds=0.1, max_backoff_seconds=1.0),
        sleep_func=clock.sleep,
    )

    payload = client.get_bytes("https://example.test/regions.xml.gz")

    assert payload.startswith(b"<REGIONS")
    assert len(session.calls) == 2
    assert clock.sleeps == [2.0]
    # The limiter should also have been paused globally.
    assert limiter._next_allowed_at == pytest.approx(2.0)


def test_429_without_retry_after_fails_closed():
    session = FakeSession([FakeResponse(429, b"slow down")])
    client = NationStatesClient(settings=make_settings(max_retries=1), session=session)

    with pytest.raises(NationStatesRetryAfterError):
        client.get_bytes("https://example.test/regions.xml.gz")

    assert len(session.calls) == 1


def test_500_retries_then_succeeds_with_backoff():
    clock = FakeClock()
    session = FakeSession(
        [
            FakeResponse(500, b"oops"),
            FakeResponse(503, b"oops"),
            FakeResponse(200, b"<REGIONS api_version=\"13\"><REGION><NAME>A</NAME></REGION></REGIONS>"),
        ]
    )
    client = NationStatesClient(
        settings=make_settings(),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep),
        retry_policy=RetryPolicy(max_retries=3, backoff_seconds=1.0, max_backoff_seconds=10.0),
        sleep_func=clock.sleep,
    )

    root = client.get_xml("https://example.test/regions.xml.gz")

    assert root.find(".//NAME").text == "A"
    assert len(session.calls) == 3
    assert clock.sleeps == [1.0, 2.0]


def test_network_error_retries_then_fails():
    clock = FakeClock()
    session = FakeSession(
        [
            requests.ConnectionError("boom"),
            requests.Timeout("later"),
            requests.ConnectionError("final"),
        ]
    )
    client = NationStatesClient(
        settings=make_settings(max_retries=2),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep),
        retry_policy=RetryPolicy(max_retries=2, backoff_seconds=0.5, max_backoff_seconds=5.0),
        sleep_func=clock.sleep,
    )

    with pytest.raises(NationStatesNetworkError):
        client.get_bytes("https://example.test/regions.xml.gz")

    assert len(session.calls) == 3
    assert clock.sleeps == [0.5, 1.0]


def test_304_returns_not_modified_without_body():
    session = FakeSession([FakeResponse(304, b"", {"Last-Modified": "Tue, 15 Dec 2026 01:02:03 GMT"})])
    client = NationStatesClient(settings=make_settings(), session=session)

    with pytest.raises(NationStatesNotModified) as exc:
        client.get_bytes(
            "https://example.test/regions.xml.gz",
            headers={"If-Modified-Since": "old"},
            allow_not_modified=True,
        )

    assert exc.value.headers["Last-Modified"] == "Tue, 15 Dec 2026 01:02:03 GMT"
    assert session.calls[0]["headers"]["If-Modified-Since"] == "old"


def test_rate_limiter_serializes_threads():
    clock = FakeClock()
    limiter = RateLimiter(min_interval_seconds=1.0, time_func=clock.time, sleep_func=clock.sleep)
    order = []
    lock = threading.Lock()

    def worker(name):
        limiter.wait()
        with lock:
            order.append((name, clock.now))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert [name for name, _ in order] == [0, 1, 2]
    assert [ts for _, ts in order] == [0.0, 1.0, 2.0]
    assert clock.sleeps == [1.0, 1.0]


def test_parse_retry_after_supports_seconds_and_http_date():
    assert parse_retry_after("12") == 12.0
    assert parse_retry_after("3.5") == 3.5
    now = time.strptime("2026-12-16 12:00:00 GMT", "%Y-%m-%d %H:%M:%S %Z")
    # Use a fixed datetime for HTTP-date parsing.
    from datetime import datetime, timezone

    parsed = parse_retry_after(
        "Wed, 16 Dec 2026 12:00:10 GMT",
        now=datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert parsed == 10.0
    assert parse_retry_after("nonsense") is None


def test_default_request_interval_is_conservative():
    from embassy_api.client import DEFAULT_REQUEST_INTERVAL_SECONDS, load_settings

    assert DEFAULT_REQUEST_INTERVAL_SECONDS >= 1.0
    settings = load_settings({})
    assert settings.request_interval_seconds >= 1.0


def test_rate_limiter_adapts_to_remaining_and_reset_headers():
    clock = FakeClock()
    limiter = RateLimiter(min_interval_seconds=1.0, time_func=clock.time, sleep_func=clock.sleep)

    limiter.observe_response_headers(
        {
            "RateLimit-Limit": "50;w=30",
            "RateLimit-Remaining": "10",
            "RateLimit-Reset": "5",
            "RateLimit-Policy": "50;w=30",
        }
    )
    assert limiter.current_interval_seconds == pytest.approx(1.0)  # max(min 1.0, reset/remaining=0.5)

    limiter.observe_response_headers(
        {
            "RateLimit-Limit": "50;w=30",
            "RateLimit-Remaining": "2",
            "RateLimit-Reset": "10",
            "RateLimit-Policy": "50;w=30",
        }
    )
    assert limiter.current_interval_seconds == pytest.approx(5.0)

    limiter.wait()  # uses adapted interval
    limiter.wait()
    assert clock.sleeps == [5.0]


def test_rate_limiter_pauses_when_remaining_is_zero():
    clock = FakeClock()
    limiter = RateLimiter(min_interval_seconds=1.0, time_func=clock.time, sleep_func=clock.sleep)

    limiter.observe_response_headers(
        {
            "RateLimit-Limit": "50;w=30",
            "RateLimit-Remaining": "0",
            "RateLimit-Reset": "7",
        }
    )

    limiter.wait()
    assert clock.sleeps == [7.0]
    assert limiter._next_allowed_at == pytest.approx(8.0)


def test_rate_limiter_ignores_malformed_headers_and_keeps_min_interval():
    clock = FakeClock()
    limiter = RateLimiter(min_interval_seconds=1.0, time_func=clock.time, sleep_func=clock.sleep)

    limiter.observe_response_headers(
        {
            "RateLimit-Limit": "bogus",
            "RateLimit-Remaining": "n/a",
            "RateLimit-Reset": "?",
            "RateLimit-Policy": "garbage",
        }
    )

    assert limiter.current_interval_seconds == pytest.approx(1.0)
    limiter.wait()
    limiter.wait()
    assert clock.sleeps == [1.0]


def test_client_observes_rate_limit_headers_during_requests():
    clock = FakeClock()
    session = FakeSession(
        [
            FakeResponse(
                200,
                b"<REGIONS></REGIONS>",
                {
                    "RateLimit-Limit": "50;w=30",
                    "RateLimit-Remaining": "1",
                    "RateLimit-Reset": "4",
                },
            ),
            FakeResponse(200, b"<REGIONS></REGIONS>"),
        ]
    )
    limiter = RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep)
    client = NationStatesClient(
        settings=make_settings(request_interval_seconds=0.0),
        session=session,
        rate_limiter=limiter,
        retry_policy=RetryPolicy(max_retries=0),
        sleep_func=clock.sleep,
    )

    client.get_bytes("https://example.test/1")
    client.get_bytes("https://example.test/2")

    assert len(session.calls) == 2
    # After first response, limiter should have adapted to reset/remaining = 4s.
    assert clock.sleeps == [4.0]


def test_refresh_worker_lock_blocks_across_processes(tmp_path):
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = tmp_path / "state"
    repo_root = Path(__file__).resolve().parents[1]
    code = textwrap.dedent(
        """
        import sys
        from embassy_state.generation import refresh_worker_lock

        root = sys.argv[1]
        timeout = float(sys.argv[2])
        try:
            with refresh_worker_lock(root, timeout=timeout):
                pass
        except TimeoutError:
            raise SystemExit(2)
        raise SystemExit(0)
        """
    )

    from embassy_state.generation import refresh_worker_lock

    with refresh_worker_lock(root, timeout=1):
        blocked = subprocess.run(
            [sys.executable, "-c", code, str(root), "0.1"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert blocked.returncode == 2, blocked.stdout + blocked.stderr

    released = subprocess.run(
        [sys.executable, "-c", code, str(root), "1"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert released.returncode == 0, released.stdout + released.stderr
