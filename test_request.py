"""Offline smoke test for NationStates client behavior.

This test uses a local mocked HTTP session and makes no live network calls.
"""

from __future__ import annotations

from embassy_api.client import NationStatesClient, RateLimiter, RetryPolicy, Settings


class _Response:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.text = content.decode("utf-8", errors="replace")


class _Session:
    def __init__(self):
        self.calls = []

    def request(self, method, url, params=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "headers": headers, "timeout": timeout})
        return _Response(200, b"<REGIONS><REGIONS>Alpha,Beta</REGIONS></REGIONS>")


def test_client_can_fetch_regions_without_live_network():
    session = _Session()
    settings = Settings(
        user_agent="EmbassyExplorer/2.0 (contact: https://example.com/contact)",
        request_interval_seconds=0.0,
        max_retries=0,
    )
    client = NationStatesClient(
        settings=settings,
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0),
        retry_policy=RetryPolicy(max_retries=0),
    )
    root = client.get_xml("https://www.nationstates.net/cgi-bin/api.cgi", params={"q": "regions"})
    assert root.tag == "REGIONS"
    assert session.calls
