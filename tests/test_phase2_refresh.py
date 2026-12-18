import json
import time
from pathlib import Path

from embassy_refresh_worker import RefreshWorker, read_refresh_status
from embassy_state.generation import GenerationStore, encode_json, refresh_worker_lock
from embassy_state.pipeline import run_region_refresh_queue
from embassy_state.refresh import (
    PRIORITY_EXISTING_REGION,
    RefreshManager,
    empty_history,
    empty_meta,
    empty_queue,
    queue_counts,
    upsert_job,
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


class DummySettings:
    user_agent = "test-agent"
    timeout_seconds = 1
    max_retries = 0
    request_interval_seconds = 0
    backoff_seconds = 0
    max_backoff_seconds = 0
    dump_url = "https://example.invalid/dump"
    api_endpoint = "https://example.invalid/api"

    def require_refresh(self):
        return self


class DummyClient:
    def __init__(self, settings=None):
        self.settings = settings
        self.closed = False

    def close(self):
        self.closed = True

    def fetch_region_embassies(self, region):
        return []


def test_run_region_queue_reports_progress(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"], "Gamma": []}
    meta = empty_meta()
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    upsert_job(queue, job_type="refresh_region_embassies", region="Gamma", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    events = []

    def fetch(region):
        return {"Alpha": ["Beta", "Delta"], "Gamma": []}[region]

    result = RefreshManager(store).run_region_queue(fetch_embassies=fetch, now="2026-12-17T01:00:00.000000Z", on_progress=events.append)

    assert result["processed"] == 2
    assert result["completed"] == 2
    assert result["failed"] == 0
    # progress should include per-job events and final idle event
    statuses = [e["status"] for e in events]
    assert "completed" in statuses
    assert statuses[-1] == "idle"
    assert events[-1]["queue_counts"]["pending"] == 0
    assert events[-1]["queue_counts"]["completed"] == 2


def test_background_worker_runs_queue_and_writes_status(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    store = GenerationStore(state_dir)
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    queue = empty_queue()
    upsert_job(queue, job_type="refresh_region_embassies", region="Alpha", priority=PRIORITY_EXISTING_REGION, now="2026-12-17T00:00:00.000000Z")
    commit_state(store, data=data, meta=meta, history=empty_history(), queue=queue)

    import embassy_refresh_worker as worker_mod

    monkeypatch.setattr(worker_mod, "load_settings", lambda: DummySettings())
    monkeypatch.setattr(worker_mod, "NationStatesClient", DummyClient)

    def fake_run_region_refresh_queue(*, store, client, now=None, limit=None, on_progress=None):
        # simulate progress + real state effect via manager
        if on_progress:
            on_progress({"status": "completed", "processed": 1, "completed": 1, "failed": 0, "queue_counts": {"pending": 0, "in_progress": 0, "completed": 1, "failed": 0, "total": 1}, "last_result": {"status": "completed", "job_id": "job1", "generation_id": 2}})
        return {"processed": 1, "completed": 1, "failed": 0, "results": [{"status": "completed", "generation_id": 2}], "queue_counts": {"pending": 0, "in_progress": 0, "completed": 1, "failed": 0, "total": 1}}

    monkeypatch.setattr(worker_mod, "run_region_refresh_queue", fake_run_region_refresh_queue)

    worker = RefreshWorker(state_dir)
    started = worker.start(mode="queue", limit=5)
    assert started["started"] is True

    # wait for background thread
    deadline = time.time() + 5
    while time.time() < deadline:
        status = read_refresh_status(state_dir)
        if status.get("state") in {"succeeded", "failed"}:
            break
        time.sleep(0.05)

    status = read_refresh_status(state_dir)
    assert status["state"] == "succeeded"
    assert status["mode"] == "queue"
    assert status["processed"] == 1
    assert status["completed"] == 1
    assert status["failed"] == 0
    assert status["latest_generation_id"] == 2
    assert "finished_at" in status


def test_background_worker_reports_failure(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    store = GenerationStore(state_dir)
    commit_state(store, data={"Alpha": []}, meta=empty_meta(), history=empty_history(), queue=empty_queue())

    import embassy_refresh_worker as worker_mod

    monkeypatch.setattr(worker_mod, "load_settings", lambda: DummySettings())
    monkeypatch.setattr(worker_mod, "NationStatesClient", DummyClient)

    def boom(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_mod, "run_region_refresh_queue", boom)

    worker = RefreshWorker(state_dir)
    started = worker.start(mode="queue")
    assert started["started"] is True

    deadline = time.time() + 5
    while time.time() < deadline:
        status = read_refresh_status(state_dir)
        if status.get("state") in {"succeeded", "failed"}:
            break
        time.sleep(0.05)

    status = read_refresh_status(state_dir)
    assert status["state"] == "failed"
    assert "boom" in status["error"]
    assert status["finished_at"]


def test_background_worker_refuses_when_lock_held(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    store = GenerationStore(state_dir)
    commit_state(store, data={"Alpha": []})

    import embassy_refresh_worker as worker_mod

    monkeypatch.setattr(worker_mod, "load_settings", lambda: DummySettings())
    monkeypatch.setattr(worker_mod, "NationStatesClient", DummyClient)

    worker = RefreshWorker(state_dir)
    with refresh_worker_lock(store.root, timeout=5):
        started = worker.start(mode="queue")
        assert started["started"] is True
        deadline = time.time() + 5
        while time.time() < deadline:
            status = read_refresh_status(state_dir)
            if status.get("state") in {"succeeded", "failed"}:
                break
            time.sleep(0.05)

    status = read_refresh_status(state_dir)
    assert status["state"] == "failed"
    assert "lock" in status["error"].lower() or "another refresh worker" in status["message"].lower()
