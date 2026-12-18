"""HTTP client for NationStates dump and API requests.

The client is intentionally fail-closed for live refresh work:
* a missing or placeholder User-Agent is a configuration error for live
  requests, not for offline local-data reads;
* 403 is non-retryable;
* 429 honors ``Retry-After`` / ``X-Retry-After`` and pauses the shared
  limiter;
* malformed XML is an error and never produces empty data.
"""

from __future__ import annotations

import os
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping, MutableMapping

import requests

API_ENDPOINT = "https://www.nationstates.net/cgi-bin/api.cgi"
DEFAULT_DUMP_URL = "https://www.nationstates.net/pages/regions.xml.gz"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = 1.0
DEFAULT_MAX_BACKOFF_SECONDS = 30.0

# NationStates documents 50 requests / 30 seconds. Bulk collection guidance is
# conservative (about 1 request/second); default to 1.0s and never faster unless
# explicitly configured.
DEFAULT_REQUEST_INTERVAL_SECONDS = 1.0

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
NON_RETRYABLE_STATUS_CODES = {400, 401, 403, 404, 405, 410}

RATE_LIMIT_HEADER_NAMES = (
    "RateLimit-Policy",
    "RateLimit-Limit",
    "RateLimit-Remaining",
    "RateLimit-Reset",
)

_PLACEHOLDER_USER_AGENT_MARKERS = (
    "example@example.com",
    "contact: example",
    "your-email",
    "your email",
    "changeme",
    "replace-me",
    "user-agent-here",
)


class NationStatesClientError(RuntimeError):
    """Base class for client errors."""


class NationStatesConfigError(NationStatesClientError):
    """Live refresh configuration is missing or invalid."""


class NationStatesRequestError(NationStatesClientError):
    """A request failed after applying the client's safety policy."""


class NationStatesHTTPError(NationStatesRequestError):
    """The server returned an unsuccessful HTTP status."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        url: str,
        headers: Mapping[str, str] | None = None,
        body_preview: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.headers = dict(headers or {})
        self.body_preview = body_preview


class NationStatesRetryAfterError(NationStatesHTTPError):
    """A 429 response had no usable retry delay."""


class NationStatesNetworkError(NationStatesRequestError):
    """A network/transport error occurred."""


class NationStatesMalformedXMLError(NationStatesRequestError):
    """A response body could not be parsed as the expected XML."""


class NationStatesNotModified(NationStatesClientError):
    """A conditional request returned 304 Not Modified."""

    def __init__(
        self,
        *,
        url: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(f"not modified: {url}")
        self.url = url
        self.headers = dict(headers or {})


@dataclass(frozen=True)
class Settings:
    """Runtime settings for live NationStates access."""

    user_agent: str | None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    request_interval_seconds: float = DEFAULT_REQUEST_INTERVAL_SECONDS
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS
    dump_url: str = DEFAULT_DUMP_URL
    api_endpoint: str = API_ENDPOINT

    @property
    def refresh_enabled(self) -> bool:
        return user_agent_is_valid(self.user_agent)

    def require_refresh(self) -> "Settings":
        if self.refresh_enabled:
            return self
        raise NationStatesConfigError(
            "Live NationStates refresh is disabled: set NATIONSTATES_USER_AGENT "
            "to a descriptive value (for example a site URL or contact email). "
            "Local data access remains available."
        )


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if self.backoff_seconds <= 0:
            raise ValueError("backoff_seconds must be positive")
        if self.max_backoff_seconds < self.backoff_seconds:
            raise ValueError("max_backoff_seconds must not be smaller than backoff_seconds")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise NationStatesConfigError(f"{name} must be a number") from exc
    if value <= 0:
        raise NationStatesConfigError(f"{name} must be greater than zero")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise NationStatesConfigError(f"{name} must be an integer") from exc
    if value < 0:
        raise NationStatesConfigError(f"{name} must not be negative")
    return value


def user_agent_is_valid(user_agent: str | None) -> bool:
    if user_agent is None:
        return False
    cleaned = user_agent.strip()
    if len(cleaned) < 8:
        return False
    lowered = cleaned.lower()
    return not any(marker in lowered for marker in _PLACEHOLDER_USER_AGENT_MARKERS)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Load settings from the environment.

    Invalid numeric settings raise ``NationStatesConfigError``. A missing or
    placeholder User-Agent does not raise here; it only disables live refresh.
    """
    source = os.environ if env is None else env

    def get(name: str) -> str | None:
        value = source.get(name)
        if value is None:
            return None
        value = value.strip()
        return value or None

    raw_user_agent = get("NATIONSTATES_USER_AGENT")

    def get_float(name: str, default: float) -> float:
        raw = get(name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except ValueError as exc:
            raise NationStatesConfigError(f"{name} must be a number") from exc
        if value <= 0:
            raise NationStatesConfigError(f"{name} must be greater than zero")
        return value

    def get_int(name: str, default: int) -> int:
        raw = get(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise NationStatesConfigError(f"{name} must be an integer") from exc
        if value < 0:
            raise NationStatesConfigError(f"{name} must not be negative")
        return value

    return Settings(
        user_agent=raw_user_agent,
        timeout_seconds=get_float(
            "NATIONSTATES_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS
        ),
        max_retries=get_int("NATIONSTATES_MAX_RETRIES", DEFAULT_MAX_RETRIES),
        request_interval_seconds=get_float(
            "NATIONSTATES_REQUEST_INTERVAL_SECONDS",
            DEFAULT_REQUEST_INTERVAL_SECONDS,
        ),
        backoff_seconds=get_float(
            "NATIONSTATES_BACKOFF_SECONDS", DEFAULT_BACKOFF_SECONDS
        ),
        max_backoff_seconds=get_float(
            "NATIONSTATES_MAX_BACKOFF_SECONDS", DEFAULT_MAX_BACKOFF_SECONDS
        ),
        dump_url=get("NATIONSTATES_DUMP_URL") or DEFAULT_DUMP_URL,
        api_endpoint=get("NATIONSTATES_API_ENDPOINT") or API_ENDPOINT,
    )


def parse_retry_after(
    value: str | None,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse a Retry-After value into seconds.

    Returns ``None`` when the value is missing or malformed.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None

    if text.isdigit():
        return float(int(text))

    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None and seconds >= 0:
        return seconds

    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    delay = (parsed.astimezone(timezone.utc) - current).total_seconds()
    return max(0.0, delay)


def _coerce_non_negative_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        # Handle "50;w=30" or "50;window=30" by taking the first numeric token.
        first = text.split(";", 1)[0].strip()
        try:
            number = float(first)
        except ValueError:
            return None
    if number < 0:
        return None
    return number


def _parse_rate_limit_window(headers: Mapping[str, str]) -> float | None:
    """Extract a window-seconds value from RateLimit headers."""
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}

    # RateLimit-Policy examples seen in the wild: "100;w=30", "60;w=60".
    # There may be multiple comma-separated policies; use the first parseable one.
    policy = lowered.get("ratelimit-policy")
    if policy:
        for part in policy.split(","):
            for token in part.split(";"):
                token = token.strip().lower()
                if token.startswith("w="):
                    parsed = _coerce_non_negative_float(token[2:])
                    if parsed and parsed > 0:
                        return parsed
                if token.startswith("window="):
                    parsed = _coerce_non_negative_float(token[7:])
                    if parsed and parsed > 0:
                        return parsed

    # Some APIs include window on RateLimit-Limit as "50;w=30".
    limit = lowered.get("ratelimit-limit")
    if limit:
        for token in limit.split(";")[1:]:
            token = token.strip().lower()
            if token.startswith("w="):
                parsed = _coerce_non_negative_float(token[2:])
                if parsed and parsed > 0:
                    return parsed
            if token.startswith("window="):
                parsed = _coerce_non_negative_float(token[7:])
                if parsed and parsed > 0:
                    return parsed
    return None


class RateLimiter:
    """Thread-safe rate limiter with global pause/adaptive support."""

    def __init__(
        self,
        *,
        min_interval_seconds: float = DEFAULT_REQUEST_INTERVAL_SECONDS,
        time_func: Callable[[], float] | None = None,
        sleep_func: Callable[[float], None] | None = None,
    ) -> None:
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds must not be negative")
        self.min_interval_seconds = float(min_interval_seconds)
        self._time = time_func or time.monotonic
        self._sleep = sleep_func or time.sleep
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0
        self._last_granted_at: float | None = None
        self._dynamic_interval_seconds = float(min_interval_seconds)

    @property
    def current_interval_seconds(self) -> float:
        with self._lock:
            return max(self.min_interval_seconds, self._dynamic_interval_seconds)

    def wait(self) -> None:
        while True:
            with self._lock:
                now = self._time()
                delay = self._next_allowed_at - now
                if delay <= 0:
                    interval = max(self.min_interval_seconds, self._dynamic_interval_seconds)
                    self._last_granted_at = now
                    self._next_allowed_at = now + interval
                    return
            self._sleep(delay)

    def pause(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            paused_until = self._time() + seconds
            if paused_until > self._next_allowed_at:
                self._next_allowed_at = paused_until

    def observe_response_headers(self, headers: Mapping[str, str] | None) -> None:
        """Adapt pacing from official rate-limit headers when present.

        This never reduces pacing below the configured minimum interval.
        Missing or malformed headers are ignored.
        """
        if not headers:
            return
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}

        limit = _coerce_non_negative_float(lowered.get("ratelimit-limit"))
        remaining = _coerce_non_negative_float(lowered.get("ratelimit-remaining"))
        reset = _coerce_non_negative_float(lowered.get("ratelimit-reset"))
        window = _parse_rate_limit_window(lowered)

        with self._lock:
            interval = self.min_interval_seconds

            # If policy gives us an explicit budget/window, use it as a floor.
            if limit and limit > 0 and window and window > 0:
                interval = max(interval, window / limit)

            now = self._time()
            if reset is not None:
                if remaining is not None and remaining <= 0:
                    # No budget left in this window; pause until reset.
                    paused_until = now + reset
                    if paused_until > self._next_allowed_at:
                        self._next_allowed_at = paused_until
                    # Keep interval conservative after reset.
                    if window and limit and limit > 0:
                        interval = max(interval, window / limit)
                    elif limit and limit > 0 and reset > 0:
                        # Fallback: spread one full window conservatively.
                        interval = max(interval, reset / limit)
                    else:
                        interval = max(interval, self.min_interval_seconds)
                elif remaining is not None and remaining > 0:
                    # Spread remaining budget over remaining window.
                    interval = max(interval, reset / remaining)
                elif window and limit and limit > 0:
                    interval = max(interval, window / limit)

            interval = max(self.min_interval_seconds, interval)
            self._dynamic_interval_seconds = interval

            # If headers indicate we should slow down, ensure the next request
            # respects the new interval relative to the last granted request.
            if self._last_granted_at is not None:
                candidate = self._last_granted_at + interval
                if candidate > self._next_allowed_at:
                    self._next_allowed_at = candidate


class NationStatesClient:
    """Centralized NationStates HTTP/XML client."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        session: requests.Session | None = None,
        rate_limiter: RateLimiter | None = None,
        retry_policy: RetryPolicy | None = None,
        time_func: Callable[[], float] | None = None,
        sleep_func: Callable[[float], None] | None = None,
    ) -> None:
        self.settings = (settings or load_settings()).require_refresh()
        self.session = session or requests.Session()
        self._owns_session = session is None
        self.rate_limiter = rate_limiter or RateLimiter(
            min_interval_seconds=self.settings.request_interval_seconds,
            time_func=time_func,
            sleep_func=sleep_func,
        )
        self.retry_policy = retry_policy or RetryPolicy(
            max_retries=self.settings.max_retries,
            backoff_seconds=self.settings.backoff_seconds,
            max_backoff_seconds=self.settings.max_backoff_seconds,
        )
        self._sleep = sleep_func or time.sleep

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def __enter__(self) -> "NationStatesClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def headers(self) -> dict[str, str]:
        return {"User-Agent": str(self.settings.user_agent)}

    def get_bytes(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> bytes:
        content, _headers = self.get_bytes_with_headers(
            url,
            params=params,
            headers=headers,
            allow_not_modified=allow_not_modified,
        )
        return content

    def get_bytes_with_headers(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        response = self._request(
            "GET",
            url,
            params=params,
            headers=headers,
            allow_not_modified=allow_not_modified,
        )
        return response.content, dict(response.headers)

    def get_xml(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> ET.Element:
        response = self._request(
            "GET",
            url,
            params=params,
            headers=headers,
            allow_not_modified=allow_not_modified,
        )
        content = response.content
        try:
            return ET.fromstring(content)
        except ET.ParseError as exc:
            preview = content[:200].decode("utf-8", errors="replace")
            raise NationStatesMalformedXMLError(
                f"malformed XML from {url}: {exc}; preview={preview!r}"
            ) from exc

    def fetch_world_regions(self) -> list[str]:
        root = self.get_xml(self.settings.api_endpoint, params={"q": "regions"})
        regions = [node.text.strip() for node in root.findall("REGIONS") if node.text]
        if not regions:
            # Some responses may provide comma-separated content in one node.
            for node in root.findall("REGIONS"):
                if node.text:
                    regions.extend(
                        [part.strip() for part in node.text.split(",") if part.strip()]
                    )
        if not regions:
            raise NationStatesMalformedXMLError(
                "world regions response did not contain any region names"
            )
        return regions

    def fetch_region_embassies(self, region: str) -> list[str]:
        root = self.get_xml(
            self.settings.api_endpoint,
            params={"region": region, "q": "embassies"},
        )
        names: list[str] = []
        for node in root.findall(".//EMBASSY"):
            if node.text and node.text.strip():
                names.append(node.text.strip())
        return names

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        allow_not_modified: bool,
    ) -> requests.Response:
        merged_headers: MutableMapping[str, str] = dict(self.headers)
        if headers:
            merged_headers.update(headers)

        attempts = self.retry_policy.max_retries + 1
        for attempt in range(1, attempts + 1):
            self.rate_limiter.wait()
            try:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    headers=dict(merged_headers),
                    timeout=self.settings.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt >= attempts:
                    raise NationStatesNetworkError(
                        f"network error for {url}: {exc}"
                    ) from exc
                self._sleep(self._backoff_delay(attempt))
                continue

            # Adapt pacing from official rate-limit headers on any HTTP response.
            self.rate_limiter.observe_response_headers(response.headers)

            if response.status_code == 304 and allow_not_modified:
                raise NationStatesNotModified(url=url, headers=response.headers)

            if response.status_code == 200:
                return response

            if response.status_code == 429:
                retry_after = self._retry_after_seconds(response.headers)
                if retry_after is None:
                    raise NationStatesRetryAfterError(
                        f"429 from {url} without a usable Retry-After header",
                        status_code=429,
                        url=url,
                        headers=response.headers,
                        body_preview=_preview(response),
                    )
                # Pause the shared limiter before any other request is allowed.
                self.rate_limiter.pause(retry_after)
                if attempt >= attempts:
                    raise NationStatesHTTPError(
                        f"429 from {url}; retry limit exhausted",
                        status_code=429,
                        url=url,
                        headers=response.headers,
                        body_preview=_preview(response),
                    )
                self._sleep(retry_after)
                continue

            if response.status_code in NON_RETRYABLE_STATUS_CODES:
                raise NationStatesHTTPError(
                    f"HTTP {response.status_code} from {url} (non-retryable)",
                    status_code=response.status_code,
                    url=url,
                    headers=response.headers,
                    body_preview=_preview(response),
                )

            if response.status_code in RETRYABLE_STATUS_CODES or response.status_code >= 500:
                if attempt >= attempts:
                    raise NationStatesHTTPError(
                        f"HTTP {response.status_code} from {url}; retry limit exhausted",
                        status_code=response.status_code,
                        url=url,
                        headers=response.headers,
                        body_preview=_preview(response),
                    )
                retry_after = self._retry_after_seconds(response.headers)
                self._sleep(retry_after if retry_after is not None else self._backoff_delay(attempt))
                continue

            raise NationStatesHTTPError(
                f"unexpected HTTP {response.status_code} from {url}",
                status_code=response.status_code,
                url=url,
                headers=response.headers,
                body_preview=_preview(response),
            )

        raise NationStatesRequestError(f"request attempts exhausted for {url}")

    def _retry_after_seconds(self, headers: Mapping[str, str]) -> float | None:
        lowered = {str(key).lower(): value for key, value in headers.items()}
        for name in ("retry-after", "x-retry-after"):
            if name in lowered:
                parsed = parse_retry_after(lowered.get(name))
                if parsed is not None:
                    return parsed
        return None

    def _backoff_delay(self, attempt: int) -> float:
        delay = self.retry_policy.backoff_seconds * (2 ** max(0, attempt - 1))
        return min(delay, self.retry_policy.max_backoff_seconds)


def _preview(response: requests.Response, limit: int = 200) -> str:
    try:
        body = response.content[:limit]
    except Exception:
        return ""
    return body.decode("utf-8", errors="replace")
