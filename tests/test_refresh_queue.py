from embassy_state.generation import GenerationStore, encode_json
from embassy_state.refresh import (
    PRIORITY_EXISTING_REGION,
    PRIORITY_NEW_REGION,
    RefreshManager,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    apply_dump_reconciliation_result,
    empty_history,
    empty_meta,
    empty_queue,
    ensure_queue,
    job_id,
    mark_job_in_progress,
    queue_counts,
    recover_abandoned_jobs,
    upsert_job,
)
from embassy_api.dump import DumpValidationResult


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


def test_recover_abandoned_jobs_returns_in_progress_to_pending():
    queue = empty_queue()
    queue["jobs"] = [
        {
            "id": "refresh_region_embassies:abc",
            "type": "refresh_region_embassies",
            "region": "Alpha",
            "status": STATUS_IN_PROGRESS,
            "priority": 50,
            "attempt_count": 1,
            "available_at": "2026-12-17T00:00:00.000000Z",
        }
    ]
    queue["active_job_id"] = "refresh_region_embassies:abc"

    recovered = recover_abandoned_jobs(queue, now="2026-12-17T01:00:00.000000Z")

    assert recovered == ["refresh_region_embassies:abc"]
    assert queue["active_job_id"] is None
    job = queue["jobs"][0]
    assert job["status"] == STATUS_PENDING
    assert job["available_at"] == "2026-12-17T01:00:00.000000Z"
    assert job["recovered_from_crash"] is True


def test_upsert_job_deduplicates_and_promotes_priority():
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_NEW_REGION, now="2026-12-17T00:01:00.000000Z")

    assert len(queue["jobs"]) == 1
    assert queue["jobs"][0]["priority"] == PRIORITY_NEW_REGION


def test_apply_dump_reconciliation_marks_inactive_and_reactivates_and_preserves_history():
    data = {"Alpha": ["Old"], "Gone": ["StillHere"]}
    meta = empty_meta()
    meta["regions"] = {
        "Alpha": {"status": "active"},
        "Gone": {"status": "active"},
        "Dormant": {"status": "inactive", "inactive_since": "2026-01-01T00:00:00.000000Z"},
    }
    history = empty_history()
    queue = empty_queue()
    dump = DumpValidationResult(
        url="https://example.test/regions.xml.gz",
        status="ok",
        regions=("Alpha", "Dormant", "NewRegion"),
        region_count=3,
        dump_sha256="abc",
        api_version="13",
        last_modified="Wed, 16 Dec 2026 10:00:00 GMT",
    )

    summary = apply_dump_reconciliation_result(
        dump=dump, data=data, meta=meta, queue=queue, history=history, now="2026-12-17T02:00:00.000000Z"
    )

    assert summary["new_regions"] == ["NewRegion"]
    assert summary["reappeared_regions"] == ["Dormant"]
    assert summary["missing_regions"] == ["Gone"]

    assert meta["regions"]["Gone"]["status"] == "inactive"
    assert meta["regions"]["Gone"]["last_missing_from_dump_at"] == "2026-12-17T02:00:00.000000Z"
    assert data["Gone"] == ["StillHere"]  # preserved

    assert meta["regions"]["Dormant"]["status"] == "active"
    assert meta["regions"]["Dormant"]["reactivated_at"] == "2026-12-17T02:00:00.000000Z"
    assert meta["regions"]["Dormant"]["inactive_since"] is None

    # New and reactivated regions are queued.
    ids = {job["id"] for job in queue["jobs"]}
    assert job_id("refresh_region_embassies", region="NewRegion") in ids
    assert job_id("refresh_region_embassies", region="Dormant") in ids
    # Missing/inactive region is not queued.
    assert job_id("refresh_region_embassies", region="Gone") not in ids

    # Dump metadata updated only for validated OK dump.
    assert meta["dump"]["validation_status"] == "ok"
    assert meta["dump"]["last_checked_at"] == "2026-12-17T02:00:00.000000Z"
    assert meta["dump"]["last_modified"] == "Wed, 16 Dec 2026 10:00:00 GMT"


def test_refresh_manager_not_modified_does_not_change_status_or_queue(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"], "Gone": ["Old"]}
    meta = empty_meta()
    meta["regions"] = {"Alpha": {"status": "active"}, "Gone": {"status": "active"}}
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    manager = RefreshManager(store)
    dump = DumpValidationResult(
        url="https://example.test/regions.xml.gz",
        status="not_modified",
        regions=(),
        region_count=0,
        last_modified="Wed, 16 Dec 2026 10:00:00 GMT",
        etag='"same"',
    )

    result = manager.apply_dump_result(dump, now="2026-12-17T03:00:00.000000Z")

    assert result["status"] == "not_modified"
    snap = store.load_latest()
    meta2 = snap.read_json("embassy_meta.json")
    queue2 = snap.read_json("refresh_queue.json")
    data2 = snap.read_json("embassy_data.json")

    assert meta2["regions"]["Gone"]["status"] == "active"  # no reconciliation on 304
    assert data2["Gone"] == ["Old"]
    assert meta2["dump"]["validation_status"] == "not_modified"
    assert meta2["dump"]["last_checked_at"] == "2026-12-17T03:00:00.000000Z"
    assert queue_counts(queue2)[STATUS_PENDING] == 1


def test_refresh_manager_recovers_in_progress_job_and_completes_without_duplicate_work(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    queue = empty_queue()
    job = upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    mark_job_in_progress(queue, job, now="2026-12-17T00:00:10.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    manager = RefreshManager(store)
    calls = []

    def fetch_embassies(region):
        calls.append(region)
        return ["Beta", "Gamma"]

    result = manager.run_next_region_job(fetch_embassies=fetch_embassies, now="2026-12-17T00:05:00.000000Z")

    assert result["status"] == "completed"
    assert calls == ["Alpha"]
    snap = store.load_latest()
    data2 = snap.read_json("embassy_data.json")
    queue2 = snap.read_json("refresh_queue.json")
    assert data2["Alpha"] == ["Beta", "Gamma"]
    assert queue_counts(queue2)[STATUS_COMPLETED] == 1
    assert queue_counts(queue2)[STATUS_IN_PROGRESS] == 0

    # Second run does no duplicate work.
    result2 = manager.run_next_region_job(fetch_embassies=fetch_embassies, now="2026-12-17T00:06:00.000000Z")
    assert result2["status"] == "idle"
    assert calls == ["Alpha"]


def test_refresh_manager_failure_does_not_mutate_current_data(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    manager = RefreshManager(store)

    def boom(region):
        raise RuntimeError("api down")

    result = manager.run_next_region_job(fetch_embassies=boom, now="2026-12-17T00:05:00.000000Z")

    assert result["status"] == "failed"
    snap = store.load_latest()
    data2 = snap.read_json("embassy_data.json")
    meta2 = snap.read_json("embassy_meta.json")
    queue2 = snap.read_json("refresh_queue.json")
    assert data2["Alpha"] == ["Beta"]
    assert meta2["regions"]["Alpha"]["last_error"] == "api down"
    assert queue_counts(queue2)[STATUS_FAILED] == 1
    assert queue_counts(queue2)[STATUS_PENDING] == 0
