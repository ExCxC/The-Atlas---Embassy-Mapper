import gzip
import io
import xml.etree.ElementTree as ET

import pytest

from embassy_api.client import (
    NationStatesClient,
    NationStatesNotModified,
    RateLimiter,
    RetryPolicy,
    Settings,
)
from embassy_api.dump import (
    DumpPlausibilityError,
    DumpRequestError,
    DumpValidationError,
    DumpVersionError,
    evaluate_dump_reconciliation,
    fetch_and_validate_dump,
    load_dump_bytes,
)


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None, url="https://example.test/dump.gz"):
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


def make_settings(**overrides):
    base = dict(
        user_agent="EmbassyExplorer/2.0 (contact: https://example.com/contact)",
        timeout_seconds=5.0,
        max_retries=0,
        request_interval_seconds=0.0,
        backoff_seconds=0.1,
        max_backoff_seconds=1.0,
        dump_url="https://www.nationstates.net/pages/regions.xml.gz",
        api_endpoint="https://www.nationstates.net/cgi-bin/api.cgi",
    )
    base.update(overrides)
    return Settings(**base)


def make_dump_bytes(regions, api_version="13"):
    root = ET.Element("REGIONS", api_version=api_version)
    for name in regions:
        region = ET.SubElement(root, "REGION")
        name_node = ET.SubElement(region, "NAME")
        name_node.text = name
    xml_bytes = ET.tostring(root, encoding="utf-8")
    return gzip.compress(xml_bytes)


def test_load_dump_bytes_parses_region_names_and_metadata():
    payload = make_dump_bytes(["Alpha", "Beta", "Gamma"])

    result = load_dump_bytes(payload, url="https://example.test/regions.xml.gz")

    assert result.status == "ok"
    assert result.region_count == 3
    assert result.regions == ("Alpha", "Beta", "Gamma")
    assert result.api_version == "13"
    assert result.dump_sha256
    assert result.decompressed_sha256


def test_load_dump_bytes_rejects_truncated_gzip():
    payload = make_dump_bytes(["Alpha", "Beta"])[:-5]

    with pytest.raises(DumpValidationError):
        load_dump_bytes(payload)


def test_load_dump_bytes_rejects_corrupt_xml():
    payload = gzip.compress(b"<REGIONS><REGION><NAME>Alpha</NAME>")

    with pytest.raises(DumpValidationError):
        load_dump_bytes(payload)


def test_load_dump_bytes_rejects_unsupported_version():
    payload = make_dump_bytes(["Alpha"], api_version="999")

    with pytest.raises(DumpVersionError):
        load_dump_bytes(payload)


def test_load_dump_bytes_rejects_missing_regions():
    root = ET.Element("REGIONS", api_version="13")
    payload = gzip.compress(ET.tostring(root, encoding="utf-8"))

    with pytest.raises(DumpValidationError):
        load_dump_bytes(payload)


def test_load_dump_bytes_rejects_duplicate_region_names_case_insensitively():
    root = ET.Element("REGIONS", api_version="13")
    for name in ["Alpha", "alpha"]:
        region = ET.SubElement(root, "REGION")
        ET.SubElement(region, "NAME").text = name
    payload = gzip.compress(ET.tostring(root, encoding="utf-8"))

    with pytest.raises(DumpValidationError):
        load_dump_bytes(payload)


def test_load_dump_bytes_rejects_implausible_mass_disappearance():
    payload = make_dump_bytes([f"Region {i}" for i in range(10)])

    with pytest.raises(DumpPlausibilityError):
        load_dump_bytes(payload, expected_region_count=100, min_region_ratio=0.5)


def test_load_dump_bytes_rejects_implausible_mass_growth():
    payload = make_dump_bytes([f"Region {i}" for i in range(100)])

    with pytest.raises(DumpPlausibilityError):
        load_dump_bytes(
            payload,
            expected_region_count=10,
            min_region_ratio=0.1,
            max_region_growth_ratio=2.0,
        )


def test_fetch_and_validate_dump_uses_conditional_headers_and_returns_metadata():
    payload = make_dump_bytes(["Alpha", "Beta"])
    session = FakeSession(
        [
            FakeResponse(
                200,
                payload,
                headers={
                    "Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT",
                    "ETag": '"abc123"',
                },
            )
        ]
    )
    client = NationStatesClient(
        settings=make_settings(),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0),
        retry_policy=RetryPolicy(max_retries=0),
    )

    result = fetch_and_validate_dump(
        client,
        if_modified_since="Tue, 15 Dec 2026 10:00:00 GMT",
        etag='"old"',
    )

    assert result.status == "ok"
    assert result.region_count == 2
    assert result.last_modified == "Wed, 16 Dec 2026 10:00:00 GMT"
    assert result.etag == '"abc123"'
    assert session.calls[0]["headers"]["If-Modified-Since"] == "Tue, 15 Dec 2026 10:00:00 GMT"
    assert session.calls[0]["headers"]["If-None-Match"] == '"old"'


def test_fetch_and_validate_dump_returns_not_modified_without_reconciliation_data():
    session = FakeSession(
        [
            FakeResponse(
                304,
                b"",
                headers={"Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT", "ETag": '"same"'},
            )
        ]
    )
    client = NationStatesClient(
        settings=make_settings(),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0),
        retry_policy=RetryPolicy(max_retries=0),
    )

    result = fetch_and_validate_dump(
        client,
        if_modified_since="Tue, 15 Dec 2026 10:00:00 GMT",
        etag='"same"',
    )

    assert result.status == "not_modified"
    assert result.regions == ()
    assert result.region_count == 0
    assert result.last_modified == "Wed, 16 Dec 2026 10:00:00 GMT"
    assert result.etag == '"same"'


def test_fetch_and_validate_dump_wraps_request_failures():
    session = FakeSession([FakeResponse(500, b"nope")])
    client = NationStatesClient(
        settings=make_settings(max_retries=0),
        session=session,
        rate_limiter=RateLimiter(min_interval_seconds=0.0),
        retry_policy=RetryPolicy(max_retries=0),
    )

    with pytest.raises(DumpRequestError):
        fetch_and_validate_dump(client)


def test_evaluate_dump_reconciliation_is_pure_and_detects_status_changes():
    known = ["Alpha", "Beta", "Gamma"]
    inactive = ["Gamma"]
    dump_regions = ["Alpha", "Gamma", "Delta"]

    result = evaluate_dump_reconciliation(
        dump_regions=dump_regions,
        known_regions=known,
        inactive_regions=inactive,
    )

    assert result.new_regions == ("Delta",)
    assert result.missing_regions == ("Beta",)
    assert result.reappeared_regions == ("Gamma",)
    assert result.active_regions == ("Alpha",)
    # Inputs unchanged.
    assert known == ["Alpha", "Beta", "Gamma"]
    assert inactive == ["Gamma"]
    assert dump_regions == ["Alpha", "Gamma", "Delta"]
