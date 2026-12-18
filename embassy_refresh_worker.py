"""Background refresh worker for Phase 2.

Runs refresh in a local background thread when explicitly requested by the UI.
It writes progress/status to a JSON file for polling. No network calls happen at
import time. The actual refresh uses RefreshManager/pipeline which enforce the
single refresh_worker_lock.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from embassy_api.client import NationStatesClient, NationStatesConfigError, load_settings
from embassy_state.generation import GenerationStore, refresh_worker_lock
from embassy_state.pipeline import run_dump_discovery, run_full_refresh, run_region_refresh_queue

STATUS_FILE = "refresh_status.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _status_path(state_dir: Path) -> Path:
    return Path(state_dir) / STATUS_FILE


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    with tmp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(str(tmp), str(path))


def read_refresh_status(state_dir: Path) -> dict[str, Any]:
    path = _status_path(state_dir)
    if not path.exists():
        return {"state": "idle", "message": "No refresh has been started."}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"state": "unknown", "message": f"Could not read refresh status: {e}"}


class RefreshWorker:
    """In-process background refresh launcher.

    Only one thread per process is started; the refresh itself also takes the
    cross-process refresh_worker_lock.
    """

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self, *, mode: str = "queue", limit: int | None = None) -> dict[str, Any]:
        """Start a background refresh if none is running.

        mode: "queue" (process queued jobs only) or "full" (dump discovery then queue).
        """
        if mode not in {"queue", "full"}:
            raise ValueError("mode must be 'queue' or 'full'")

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {"started": False, "reason": "already_running", "status": read_refresh_status(self.state_dir)}

            run_id = uuid.uuid4().hex
            status = {
                "run_id": run_id,
                "state": "running",
                "mode": mode,
                "started_at": _utc_now(),
                "finished_at": None,
                "message": "Starting refresh worker...",
                "error": None,
                "processed": 0,
                "completed": 0,
                "failed": 0,
                "queue_counts": None,
                "dump": None,
                "last_result": None,
                "latest_generation_id": None,
            }
            _atomic_write_json(_status_path(self.state_dir), status)

            t = threading.Thread(
                target=self._run,
                kwargs={"run_id": run_id, "mode": mode, "limit": limit},
                name=f"embassy-refresh-{run_id[:8]}",
                daemon=True,
            )
            self._thread = t
            t.start()
            return {"started": True, "run_id": run_id, "status": status}

    def _write(self, payload: dict[str, Any]) -> None:
        _atomic_write_json(_status_path(self.state_dir), payload)

    def _run(self, *, run_id: str, mode: str, limit: int | None) -> None:
        store = GenerationStore(self.state_dir)
        status = read_refresh_status(self.state_dir)
        status.update({"run_id": run_id, "state": "running", "mode": mode})
        if not status.get("started_at"):
            status["started_at"] = _utc_now()

        def progress(event: dict[str, Any]) -> None:
            # Copy to avoid mutating caller-owned structures unexpectedly.
            s = read_refresh_status(self.state_dir)
            if s.get("run_id") != run_id:
                return
            s["state"] = "running"
            s["message"] = _progress_message(event)
            if "processed" in event:
                s["processed"] = event.get("processed")
            if "completed" in event:
                s["completed"] = event.get("completed")
            if "failed" in event:
                s["failed"] = event.get("failed")
            if "queue_counts" in event:
                s["queue_counts"] = event.get("queue_counts")
            if event.get("status") == "dump_complete":
                s["dump"] = event.get("dump")
                s["message"] = f"Dump discovery complete ({(event.get('dump') or {}).get('status')}). Processing queue..."
            last = event.get("last_result")
            if isinstance(last, dict):
                s["last_result"] = {
                    "status": last.get("status"),
                    "job_id": last.get("job_id"),
                    "generation_id": last.get("generation_id"),
                    "error": last.get("error"),
                }
                if last.get("generation_id") is not None:
                    s["latest_generation_id"] = last.get("generation_id")
            # queue counts can expose latest generation indirectly not needed
            s["updated_at"] = _utc_now()
            self._write(s)

        client = None
        try:
            settings = load_settings().require_refresh()
            # Fail fast if another worker owns the cross-process lock.
            try:
                lock_cm = refresh_worker_lock(store.root, timeout=0)
                lock_cm.__enter__()
                lock_cm.__exit__(None, None, None)
            except TimeoutError:
                raise RuntimeError("Another refresh worker is already running (refresh worker lock is held).")
            except Exception:
                # If lock probing fails for unexpected reasons, proceed and let the real
                # refresh call enforce locking.
                pass

            status["message"] = "Loading settings and starting refresh..."
            status["updated_at"] = _utc_now()
            self._write(status)

            client = NationStatesClient(settings=settings)

            if mode == "full":
                status["message"] = "Running dump discovery..."
                self._write(status)
                result = run_full_refresh(store=store, client=client, limit=limit, on_progress=progress)
            else:
                status["message"] = "Processing queued region refresh jobs..."
                self._write(status)
                result = run_region_refresh_queue(store=store, client=client, limit=limit, on_progress=progress)

            final = read_refresh_status(self.state_dir)
            if final.get("run_id") != run_id:
                return
            final.update(
                {
                    "state": "succeeded",
                    "finished_at": _utc_now(),
                    "updated_at": _utc_now(),
                    "message": _final_message(mode, result),
                    "result": result,
                    "error": None,
                }
            )
            # Capture latest generation if available from queue result
            q = (result.get("queue") if isinstance(result, dict) and "queue" in result else result) or {}
            if isinstance(q, dict):
                final["processed"] = q.get("processed", final.get("processed"))
                final["completed"] = q.get("completed", final.get("completed"))
                final["failed"] = q.get("failed", final.get("failed"))
                final["queue_counts"] = q.get("queue_counts", final.get("queue_counts"))
                # Try to get generation id from last result
                results = q.get("results") or []
                for item in reversed(results):
                    if isinstance(item, dict) and item.get("generation_id") is not None:
                        final["latest_generation_id"] = item.get("generation_id")
                        break
            if isinstance(result, dict) and isinstance(result.get("dump"), dict):
                final["dump"] = result.get("dump")
            self._write(final)
        except Exception as e:
            final = read_refresh_status(self.state_dir)
            if final.get("run_id") != run_id:
                return
            final.update(
                {
                    "state": "failed",
                    "finished_at": _utc_now(),
                    "updated_at": _utc_now(),
                    "message": f"Refresh failed: {e}",
                    "error": str(e),
                }
            )
            self._write(final)
        finally:
            try:
                if client is not None:
                    client.close()
            except Exception:
                pass


def _progress_message(event: dict[str, Any]) -> str:
    status = event.get("status")
    processed = event.get("processed", 0)
    completed = event.get("completed", 0)
    failed = event.get("failed", 0)
    if status == "idle":
        return f"Queue idle. Processed={processed}, completed={completed}, failed={failed}."
    last = event.get("last_result") or {}
    region = None
    if isinstance(last, dict):
        region = (last.get("result") or {}).get("region") if isinstance(last.get("result"), dict) else None
        region = region or last.get("region")
        if not region and isinstance(last.get("job_id"), str) and ":" in last["job_id"]:
            # job id is hashed; don't guess region
            region = None
    if status == "completed":
        return f"Completed job ({processed} processed, {completed} ok, {failed} failed)."
    if status == "failed":
        err = (last.get("error") if isinstance(last, dict) else None) or "error"
        return f"Job failed ({processed} processed, {completed} ok, {failed} failed): {err}"
    return f"Refresh running ({processed} processed, {completed} ok, {failed} failed)."


def _final_message(mode: str, result: Any) -> str:
    if not isinstance(result, dict):
        return "Refresh finished."
    if mode == "full":
        dump = result.get("dump") or {}
        q = result.get("queue") or {}
        return (
            f"Full refresh finished. Dump={dump.get('status')}. "
            f"Queue processed={q.get('processed', 0)}, completed={q.get('completed', 0)}, failed={q.get('failed', 0)}."
        )
    return (
        f"Queue refresh finished. Processed={result.get('processed', 0)}, "
        f"completed={result.get('completed', 0)}, failed={result.get('failed', 0)}."
    )
