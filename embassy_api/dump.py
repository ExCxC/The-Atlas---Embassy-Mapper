"""Daily dump download and validation.

This module handles dump retrieval and validation only. It does not mutate
state files, queue jobs, or region statuses. Callers decide what to do with a
validated result.
"""

from __future__ import annotations

import gzip
import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from .client import (
    DEFAULT_DUMP_URL,
    NationStatesClient,
    NationStatesClientError,
    NationStatesNotModified,
    NationStatesRequestError,
)

# Configurable by callers/tests; default is intentionally strict but can be
# widened when the live dump format is confirmed during an approved run.
SUPPORTED_DUMP_VERSIONS = ("12", "13")


class DumpError(NationStatesClientError):
    """Base class for dump errors."""


class DumpRequestError(DumpError):
    """The dump could not be downloaded."""


class DumpValidationError(DumpError):
    """The dump was downloaded but failed validation."""


class DumpVersionError(DumpValidationError):
    """The dump XML version is missing or unsupported."""


class DumpPlausibilityError(DumpValidationError):
    """The dump looked structurally valid but failed a safety check."""


@dataclass(frozen=True)
class DumpValidationResult:
    url: str
    status: str  # "ok" or "not_modified"
    regions: tuple[str, ...] = ()
    region_count: int = 0
    dump_sha256: str | None = None
    decompressed_sha256: str | None = None
    last_modified: str | None = None
    etag: str | None = None
    api_version: str | None = None
    byte_size: int | None = None
    decompressed_size: int | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class DumpReconciliation:
    """Pure planning result; no state is mutated."""

    new_regions: tuple[str, ...] = ()
    missing_regions: tuple[str, ...] = ()
    reappeared_regions: tuple[str, ...] = ()
    active_regions: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        return bool(self.new_regions or self.missing_regions or self.reappeared_regions)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            text = str(value).strip()
            return text or None
    return None


def load_dump_bytes(
    payload: bytes,
    *,
    url: str = DEFAULT_DUMP_URL,
    supported_versions: Sequence[str] = SUPPORTED_DUMP_VERSIONS,
    min_regions: int = 1,
    expected_region_count: int | None = None,
    min_region_ratio: float = 0.5,
    max_region_growth_ratio: float = 5.0,
) -> DumpValidationResult:
    """Validate raw gzip-compressed regions dump bytes."""
    if not payload:
        raise DumpValidationError("dump payload was empty")

    try:
        decompressed = gzip.decompress(payload)
    except (OSError, EOFError) as exc:
        raise DumpValidationError(f"dump gzip decompression failed: {exc}") from exc

    if not decompressed:
        raise DumpValidationError("decompressed dump payload was empty")

    try:
        root = ET.fromstring(decompressed)
    except ET.ParseError as exc:
        raise DumpValidationError(f"dump XML parse failed: {exc}") from exc

    root_tag = root.tag.split("}", 1)[-1].upper()
    if root_tag != "REGIONS":
        raise DumpValidationError(
            f"unexpected dump root tag {root.tag!r}; expected REGIONS"
        )

    api_version = root.attrib.get("api_version")
    if api_version is not None:
        api_version = api_version.strip() or None
    if supported_versions:
        if api_version is None:
            raise DumpVersionError(
                "dump is missing api_version; refusing to guess format"
            )
        if api_version not in set(str(v) for v in supported_versions):
            raise DumpVersionError(
                f"unsupported dump api_version {api_version!r}; "
                f"supported={list(supported_versions)!r}"
            )

    names: list[str] = []
    seen: set[str] = set()
    for node in root.findall(".//REGION/NAME"):
        if node.text is None:
            continue
        name = node.text.strip()
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            raise DumpValidationError(
                f"dump contains duplicate region name after normalization: {name!r}"
            )
        seen.add(key)
        names.append(name)

    # Fallback for simpler region-list structures.
    if not names:
        for node in root.findall(".//NAME"):
            if node.text is None:
                continue
            name = node.text.strip()
            if not name:
                continue
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            names.append(name)

    if len(names) < min_regions:
        raise DumpValidationError(
            f"dump contained too few regions: {len(names)} < {min_regions}"
        )

    if expected_region_count is not None and expected_region_count > 0:
        minimum = max(min_regions, int(expected_region_count * min_region_ratio))
        if len(names) < minimum:
            raise DumpPlausibilityError(
                "dump region count failed plausibility check: "
                f"got {len(names)}, expected at least {minimum} based on "
                f"previous count {expected_region_count}"
            )
        maximum = int(expected_region_count * max_region_growth_ratio)
        if len(names) > maximum:
            raise DumpPlausibilityError(
                "dump region count failed plausibility check: "
                f"got {len(names)}, expected at most {maximum} based on "
                f"previous count {expected_region_count}"
            )

    return DumpValidationResult(
        url=url,
        status="ok",
        regions=tuple(names),
        region_count=len(names),
        dump_sha256=_sha256(payload),
        decompressed_sha256=_sha256(decompressed),
        api_version=api_version,
        byte_size=len(payload),
        decompressed_size=len(decompressed),
    )


def fetch_and_validate_dump(
    client: NationStatesClient,
    *,
    url: str | None = None,
    if_modified_since: str | None = None,
    etag: str | None = None,
    supported_versions: Sequence[str] = SUPPORTED_DUMP_VERSIONS,
    expected_region_count: int | None = None,
    min_region_ratio: float = 0.5,
    max_region_growth_ratio: float = 5.0,
) -> DumpValidationResult:
    """Download and validate the regions dump.

    A 304 response returns a ``not_modified`` result and no region list.
    Callers must not perform status reconciliation in that case.
    """
    dump_url = url or client.settings.dump_url
    headers: dict[str, str] = {}
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since
    if etag:
        headers["If-None-Match"] = etag

    try:
        payload, response_headers = client.get_bytes_with_headers(
            dump_url,
            headers=headers or None,
            allow_not_modified=True,
        )
    except NationStatesNotModified as exc:
        return DumpValidationResult(
            url=dump_url,
            status="not_modified",
            last_modified=_header(exc.headers, "Last-Modified") or if_modified_since,
            etag=_header(exc.headers, "ETag") or etag,
        )
    except NationStatesRequestError as exc:
        raise DumpRequestError(f"dump request failed: {exc}") from exc

    result = load_dump_bytes(
        payload,
        url=dump_url,
        supported_versions=supported_versions,
        expected_region_count=expected_region_count,
        min_region_ratio=min_region_ratio,
        max_region_growth_ratio=max_region_growth_ratio,
    )

    return DumpValidationResult(
        **{
            **result.__dict__,
            "last_modified": _header(response_headers, "Last-Modified") or if_modified_since,
            "etag": _header(response_headers, "ETag") or etag,
        }
    )


def evaluate_dump_reconciliation(
    *,
    dump_regions: Iterable[str],
    known_regions: Iterable[str],
    inactive_regions: Iterable[str] = (),
) -> DumpReconciliation:
    """Compute dump-driven region status changes.

    Pure function. It does not mutate metadata, history, or queues.
    """
    dump = {name.strip().casefold(): name.strip() for name in dump_regions if name and name.strip()}
    known = {name.strip().casefold(): name.strip() for name in known_regions if name and name.strip()}
    inactive = {
        name.strip().casefold(): name.strip() for name in inactive_regions if name and name.strip()
    }

    dump_keys = set(dump)
    known_keys = set(known)
    inactive_keys = set(inactive)

    new = tuple(sorted((dump[k] for k in dump_keys - known_keys), key=str.casefold))
    missing = tuple(sorted((known[k] for k in known_keys - dump_keys), key=str.casefold))
    reappeared = tuple(
        sorted((dump[k] for k in dump_keys & inactive_keys), key=str.casefold)
    )
    active = tuple(sorted((dump[k] for k in dump_keys & known_keys - inactive_keys), key=str.casefold))
    return DumpReconciliation(
        new_regions=new,
        missing_regions=missing,
        reappeared_regions=reappeared,
        active_regions=active,
    )
