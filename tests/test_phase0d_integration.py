import gzip
import json
import xml.etree.ElementTree as ET

from embassy_api.client import NationStatesClient, RateLimiter, RetryPolicy, Settings
from embassy_api.dump import DumpValidationResult, fetch_and_validate_dump
from embassy_state.generation import GenerationStore, encode_json
from embassy_state.pipeline import run_dump_discovery, run_full_refresh, run_region_refresh_queue
from embassy_state.refresh import (
    PRIORITY_EXISTING_REGION,
    RefreshManager,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    apply_dump_reconciliation_result,
    empty_history,
    empty_meta,
    empty_queue,
    mark_job_in_progress,
    queue_counts,
    relationship_key,
    upsert_job,
)


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.text = content.decode("utf-8", errors="replace")


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, headers=None, timeout=None):
        call = {
            "method": method,
            "url": url,
            "params": dict(params or {}),
            "headers": dict(headers or {}),
            "timeout": timeout,
        }
        self.calls.append(call)
        if not self.responses:
            raise AssertionError("no more fake responses")
        # Allow callable dispatch for flexible tests.
        first = self.responses[0]
        if callable(first):
            self.responses.pop(0)
            return first(call)
        return self.responses.pop(0)


def make_settings(**overrides):
    base = dict(
        user_agent="EmbassyExplorer/2.0 (contact: https://example.com/contact)",
        request_interval_seconds=0.0,
        max_retries=0,
        timeout_seconds=1.0,
    )
    base.update(overrides)
    return Settings(**base)


def make_client(session, *, clock=None, settings=None, limiter=None, retry_policy=None):
    clock = clock or FakeClock()
    return NationStatesClient(
        settings=settings or make_settings(),
        session=session,
        rate_limiter=limiter or RateLimiter(min_interval_seconds=0.0, time_func=clock.time, sleep_func=clock.sleep),
        retry_policy=retry_policy or RetryPolicy(max_retries=0),
        sleep_func=clock.sleep,
    )


def commit_state(store, *, data, meta=None, history=None, queue=None, parent_generation_id=None):
    return store.commit(
        {
            "embassy_data.json": encode_json(data),
            "embassy_meta.json": encode_json(meta or empty_meta()),
            "embassy_history.json": encode_json(history or empty_history()),
            "refresh_queue.json": encode_json(queue or empty_queue()),
        },
        source={"kind": "test"},
        change_summary={"kind": "test"},
        parent_generation_id=parent_generation_id,
    )


def build_dump_bytes(region_names, api_version="13"):
    root = ET.Element("REGIONS", api_version=api_version)
    for name in region_names:
        region = ET.SubElement(root, "REGION")
        ET.SubElement(region, "NAME").text = name
    xml_bytes = ET.tostring(root, encoding="utf-8")
    return gzip.compress(xml_bytes)


def embassies_xml(names):
    items = "".join(f"<EMBASSY>{name}</EMBASSY>" for name in names)
    return f"<?xml version='1.0'?><REGION><EMBASSIES>{items}</EMBASSIES></REGION>".encode("utf-8")


def test_end_to_end_dump_reconciliation_queue_refresh_history_and_commits(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {
        "Alpha": ["Beta"],
        "Gone": ["OldFriend"],
        "Dormant": ["Legacy"],
    }
    meta = empty_meta()
    meta["regions"] = {
        "Alpha": {"status": "active"},
        "Gone": {"status": "active"},
        "Dormant": {"status": "inactive", "inactive_since": "2026-01-01T00:00:00.000000Z"},
    }
    history = empty_history()
    # Seed a currently-removed directional relationship so reactivation closes episode.
    history["relationships"][relationship_key("NewRegion", "Alpha")] = {
        "source": "NewRegion",
        "target": "Alpha",
        "source_key": "newregion",
        "target_key": "alpha",
        "episodes": [{"removed_at": "2026-11-01T00:00:00.000000Z", "restored_at": None, "reason": "missing_from_api"}],
        "currently_removed": True,
    }
    commit_state(store, data=data, meta=meta, history=history, queue=empty_queue())

    dump_bytes = build_dump_bytes(["Alpha", "Dormant", "NewRegion"])

    def region_response(call):
        region = call["params"]["region"]
        if region == "NewRegion":
            return FakeResponse(200, embassies_xml(["Alpha"]), {"RateLimit-Limit": "50;w=30", "RateLimit-Remaining": "49", "RateLimit-Reset": "1"})
        if region == "Dormant":
            return FakeResponse(200, embassies_xml(["Legacy"]), {"RateLimit-Limit": "50;w=30", "RateLimit-Remaining": "48", "RateLimit-Reset": "1"})
        if region == "Alpha":
            return FakeResponse(200, embassies_xml(["Beta", "Gamma"]), {"RateLimit-Limit": "50;w=30", "RateLimit-Remaining": "47", "RateLimit-Reset": "1"})
        raise AssertionError(f"unexpected region refresh: {region}")

    session = FakeSession([
        FakeResponse(200, dump_bytes, {"Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT", "ETag": '"dump-v1"'}),
        region_response,
        region_response,
        region_response,
    ])
    client = make_client(session)

    result = run_full_refresh(store=store, client=client, now="2026-12-17T10:00:00.000000Z")

    assert result["dump"]["status"] == "ok"
    assert result["dump"]["new_regions"] == ["NewRegion"]
    assert result["dump"]["reappeared_regions"] == ["Dormant"]
    assert result["dump"]["missing_regions"] == ["Gone"]
    # Only new + reactivated regions are queued by dump reconciliation.
    assert result["queue"]["completed"] == 2
    assert result["queue"]["failed"] == 0

    snap = store.load_latest()
    data2 = snap.read_json("embassy_data.json")
    meta2 = snap.read_json("embassy_meta.json")
    history2 = snap.read_json("embassy_history.json")
    queue2 = snap.read_json("refresh_queue.json")

    # Missing region marked inactive; data preserved; not queued.
    assert meta2["regions"]["Gone"]["status"] == "inactive"
    assert meta2["regions"]["Gone"]["last_missing_from_dump_at"] == "2026-12-17T10:00:00.000000Z"
    assert data2["Gone"] == ["OldFriend"]
    assert all(job.get("region") != "Gone" for job in queue2["jobs"])

    # Reactivated region active and refreshed; data preserved then refreshed by API result.
    assert meta2["regions"]["Dormant"]["status"] == "active"
    assert meta2["regions"]["Dormant"]["reactivated_at"] == "2026-12-17T10:00:00.000000Z"
    assert data2["Dormant"] == ["Legacy"]

    # New region added and refreshed.
    assert data2["NewRegion"] == ["Alpha"]

    # Existing active region was not enqueued by dump reconciliation; unchanged.
    assert data2["Alpha"] == ["Beta"]

    # Directional history: NewRegion -> Alpha reactivated episode closed.
    rec = history2["relationships"][relationship_key("NewRegion", "Alpha")]
    assert rec["currently_removed"] is False
    assert rec["episodes"][0]["restored_at"] == "2026-12-17T10:00:00.000000Z"
    # No reverse edge created by this pipeline.
    assert relationship_key("Alpha", "NewRegion") not in history2["relationships"]

    counts = queue_counts(queue2)
    assert counts[STATUS_COMPLETED] == 2
    assert counts[STATUS_PENDING] == 0
    assert counts[STATUS_IN_PROGRESS] == 0

    # Dump request + 2 region refresh API calls only.
    assert session.calls[0]["url"].endswith("/pages/regions.xml.gz")
    refreshed = {c["params"]["region"] for c in session.calls[1:]}
    assert refreshed == {"Dormant", "NewRegion"}


def test_304_dump_does_not_clear_queue_or_mutate_region_status(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"], "Gone": ["OldFriend"]}
    meta = empty_meta()
    meta["regions"] = {"Alpha": {"status": "active"}, "Gone": {"status": "active"}}
    meta["dump"]["last_modified"] = "Wed, 16 Dec 2026 10:00:00 GMT"
    meta["dump"]["etag"] = '"dump-v1"'
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    session = FakeSession([
        FakeResponse(304, b"", {"Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT", "ETag": '"dump-v1"'}),
    ])
    client = make_client(session)

    result = run_dump_discovery(store=store, client=client, now="2026-12-17T11:00:00.000000Z")

    assert result["status"] == "not_modified"
    snap = store.load_latest()
    data2 = snap.read_json("embassy_data.json")
    meta2 = snap.read_json("embassy_meta.json")
    queue2 = snap.read_json("refresh_queue.json")

    assert data2 == data
    assert meta2["regions"]["Gone"]["status"] == "active"  # not reconciled on 304
    assert meta2["dump"]["validation_status"] == "not_modified"
    assert meta2["dump"]["last_checked_at"] == "2026-12-17T11:00:00.000000Z"
    assert meta2["dump"]["last_modified"] == "Wed, 16 Dec 2026 10:00:00 GMT"
    assert queue_counts(queue2)[STATUS_PENDING] == 1

    # Conditional headers were sent.
    assert session.calls[0]["headers"]["If-Modified-Since"] == "Wed, 16 Dec 2026 10:00:00 GMT"
    assert session.calls[0]["headers"]["If-None-Match"] == '"dump-v1"'


def test_failed_refresh_preserves_data_and_records_failure_then_later_success(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    # 503 then 503 (max_retries=1) causes failure; no data mutation.
    session = FakeSession([
        FakeResponse(503, b"oops"),
        FakeResponse(503, b"oops"),
        FakeResponse(200, embassies_xml(["Beta", "Gamma"])),
    ])
    client = make_client(session, retry_policy=RetryPolicy(max_retries=1, backoff_seconds=0.01, max_backoff_seconds=0.01))

    manager = RefreshManager(store)
    fail = manager.run_next_region_job(fetch_embassies=client.fetch_region_embassies, now="2026-12-17T12:00:00.000000Z")
    assert fail["status"] == "failed"

    snap = store.load_latest()
    data2 = snap.read_json("embassy_data.json")
    meta2 = snap.read_json("embassy_meta.json")
    queue2 = snap.read_json("refresh_queue.json")
    assert data2["Alpha"] == ["Beta"]
    assert "HTTP 503" in meta2["regions"]["Alpha"]["last_error"]
    assert queue_counts(queue2)[STATUS_FAILED] == 1

    # Requeue and succeed.
    manager.enqueue_region_refresh("Alpha", now="2026-12-17T12:10:00.000000Z")
    ok = manager.run_next_region_job(fetch_embassies=client.fetch_region_embassies, now="2026-12-17T12:10:00.000000Z")
    assert ok["status"] == "completed"

    snap2 = store.load_latest()
    data3 = snap2.read_json("embassy_data.json")
    meta3 = snap2.read_json("embassy_meta.json")
    queue3 = snap2.read_json("refresh_queue.json")
    assert data3["Alpha"] == ["Beta", "Gamma"]
    assert meta3["regions"]["Alpha"]["last_error"] is None
    assert queue_counts(queue3)[STATUS_COMPLETED] == 1


def test_crash_recovery_then_pipeline_completes_without_duplicate_work(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    queue = empty_queue()
    job = upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    mark_job_in_progress(queue, job, now="2026-12-17T00:00:10.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    # No dump change; then one successful region refresh.
    dump_bytes = build_dump_bytes(["Alpha"])
    session = FakeSession([
        FakeResponse(200, dump_bytes, {"Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT"}),
        FakeResponse(200, embassies_xml(["Beta"])),
    ])
    client = make_client(session)

    result = run_full_refresh(store=store, client=client, now="2026-12-17T13:00:00.000000Z")

    # Dump applied (ok) and queue processed exactly once.
    assert result["dump"]["status"] == "ok"
    assert result["queue"]["completed"] == 1
    assert result["queue"]["failed"] == 0
    # recovery happened inside run_next_region_job_locked
    assert result["queue"]["results"][0]["recovered"] == [job["id"]]
    assert result["queue"]["results"][1]["status"] == "idle"

    snap = store.load_latest()
    queue2 = snap.read_json("refresh_queue.json")
    assert queue_counts(queue2)[STATUS_COMPLETED] == 1
    assert queue_counts(queue2)[STATUS_IN_PROGRESS] == 0
    assert queue_counts(queue2)[STATUS_PENDING] == 0

    # Only one region API call was made.
    region_calls = [c for c in session.calls if c["params"].get("q") == "embassies"]
    assert len(region_calls) == 1


def test_dump_fetch_validation_uses_conditional_headers_and_not_modified(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": []}
    meta = empty_meta()
    meta["dump"]["last_modified"] = "Wed, 16 Dec 2026 10:00:00 GMT"
    meta["dump"]["etag"] = '"etag-1"'
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=empty_queue())

    session = FakeSession([
        FakeResponse(304, b"", {"Last-Modified": "Wed, 16 Dec 2026 10:00:00 GMT", "ETag": '"etag-1"'}),
    ])
    client = make_client(session)
    dump = fetch_and_validate_dump(client, if_modified_since=meta["dump"]["last_modified"], etag=meta["dump"]["etag"])
    assert dump.status == "not_modified"
    assert session.calls[0]["headers"]["If-Modified-Since"] == "Wed, 16 Dec 2026 10:00:00 GMT"
    assert session.calls[0]["headers"]["If-None-Match"] == '"etag-1"'
