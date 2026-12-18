import requests
import time
import xml.etree.ElementTree as ET
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import tempfile
import shutil
import datetime
from datetime import timezone
import threading
from json import JSONDecodeError

try:
    from tqdm import tqdm
except Exception:
    # Provide a tiny fallback tqdm-compatible wrapper so the script still runs
    class _DummyTqdm:
        def __init__(self, total=0, desc=None):
            self.total = total
            self.desc = desc
        def update(self, n=1):
            return
        def close(self):
            return
    def tqdm(total=0, desc=None):
        return _DummyTqdm(total=total, desc=desc)


# CONFIG
USER_AGENT = os.environ.get("NATIONSTATES_USER_AGENT", "")
OUTPUT_FILE = os.environ.get("EMBASSY_DATA_FILE", "embassy_data.json")
# Rate limiting: process-wide minimum interval between requests (seconds).
# Conservative default for NationStates API.
REQUESTS_PER_SECOND = 1.0
MIN_INTERVAL = 1.0 / REQUESTS_PER_SECOND
MAX_WORKERS = int(os.environ.get("EMBASSY_MAX_WORKERS", "1"))
SAVE_EVERY = 500  # Save less frequently to reduce disk I/O

# Retry/backoff settings for transient failures
RETRY_TOTAL = 3
RETRY_BACKOFF_FACTOR = 1.0

# Small safety: how long to wait between periodic batches (not per-request)
DELAY = 0.0


class RateLimiter:
    """Simple token-bucket-like rate limiter for synchronous code."""

    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            to_wait = max(0.0, self.min_interval - elapsed)
            if to_wait:
                time.sleep(to_wait)
            self._last = time.monotonic()


def atomic_save_json(data, path):
    """Write JSON atomically to avoid corruption."""
    dirpath = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tmpembassy-", dir=dirpath, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmpf:
            json.dump(data, tmpf, indent=2)
            tmpf.flush()
            os.fsync(tmpf.fileno())
        if os.path.exists(path):
            backup = path + ".bak"
            shutil.copy2(path, backup)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def load_existing_data(output_file=OUTPUT_FILE):
    if os.path.exists(output_file):
        try:
            with open(output_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except JSONDecodeError:
            ts = datetime.datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_name = output_file + f".corrupt.{ts}.bak"
            shutil.copy2(output_file, backup_name)
            print(f"Warning: {output_file} is corrupt. Backed up to {backup_name}. Starting fresh.")
            return {}
    return {}


def build_session(user_agent=USER_AGENT, max_workers=MAX_WORKERS):
    if not user_agent or "example@example.com" in user_agent.lower():
        raise RuntimeError(
            "NATIONSTATES_USER_AGENT is required for live API access. "
            "Set a descriptive User-Agent before running the legacy crawler."
        )
    session = requests.Session()
    retry_strategy = Retry(
        total=RETRY_TOTAL,
        backoff_factor=RETRY_BACKOFF_FACTOR,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"],
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=max_workers, pool_maxsize=max_workers)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": user_agent})
    return session


def fetch_regions(session):
    url = "https://www.nationstates.net/cgi-bin/api.cgi?q=regions"
    response = session.get(url, timeout=(10, 30))
    if response.status_code != 200:
        raise RuntimeError(f"API Error {response.status_code}")
    root = ET.fromstring(response.text)
    regions_node = root.find("REGIONS")
    if regions_node is None or not regions_node.text:
        raise RuntimeError("No REGIONS found in API response")
    return [r for r in regions_node.text.split(",") if r]


def fetch_embassy(region, session, rate_limiter):
    """Fetch embassies for a region.

    Returns (region, embassies_list) on success, or (region, None) on failure.
    Failures NEVER overwrite existing data.
    """
    r_url = f"https://www.nationstates.net/cgi-bin/api.cgi?region={region}&q=embassies"
    try:
        rate_limiter.wait()
        r = session.get(r_url, timeout=10)
        if r.status_code != 200:
            print(f"[{r.status_code}] Skipped {region} (no data overwrite)")
            return region, None
        r_root = ET.fromstring(r.text)
        embassies = [e.text for e in r_root.findall(".//EMBASSY") if e.text]
        return region, embassies
    except requests.Timeout:
        print(f"Timeout on {region}, skipping (no data overwrite).")
        return region, None
    except requests.RequestException as e:
        print(f"Network error on {region}: {e} (no data overwrite)")
        return region, None
    except ET.ParseError:
        print(f"XML error on {region}, skipping malformed data (no data overwrite).")
        return region, None
    except Exception as e:
        print(f"Unexpected error on {region}: {e} (no data overwrite)")
        return region, None


def main(output_file=OUTPUT_FILE):
    embassy_data = load_existing_data(output_file)

    print("Fetching all regions from NationStates API...")
    session = build_session()
    regions = fetch_regions(session)

    print(f"Total regions: {len(regions)}")
    print(f"Regions already crawled: {len(embassy_data)}")

    regions_to_crawl = [r for r in regions if r not in embassy_data]
    progress = tqdm(total=len(regions_to_crawl), desc="Crawling embassies (safe)")

    rate_limiter = RateLimiter(MIN_INTERVAL)
    completed = 0
    lock = threading.Lock()

    try:
        for i in range(0, len(regions_to_crawl), MAX_WORKERS):
            batch = regions_to_crawl[i:i+MAX_WORKERS]
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                future_to_region = {executor.submit(fetch_embassy, region, session, rate_limiter): region for region in batch}
                for future in as_completed(future_to_region):
                    region, embassies = future.result()
                    with lock:
                        if embassies is not None:
                            embassy_data[region] = embassies
                        completed += 1
                    progress.update(1)

            atomic_save_json(embassy_data, output_file)
            time.sleep(DELAY)
    except KeyboardInterrupt:
        print("\nInterrupted by user - saving progress...")
        atomic_save_json(embassy_data, output_file)
    finally:
        progress.close()

    print(f"Done! Embassy data saved to {output_file}")


if __name__ == "__main__":
    main()
