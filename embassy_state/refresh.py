"""Persistent refresh queue, dump reconciliation, and directional history.

This module mutates only in-memory state structures and commits them through
GenerationStore. It never touches legacy source files.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from embassy_api.dump import DumpValidationResult, evaluate_dump_reconciliation
from embassy_state.generation import (
    DATA_FILE,
    HISTORY_FILE,
    META_FILE,
    QUEUE_FILE,
    GenerationStore,
    encode_json,
    refresh_worker_lock,
)

JOB_DUMP_DISCOVERY = "dump_discovery"
JOB_REFRESH_REGION = "refresh_region_embassies"

STATUS_PENDING = "pending"
STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

PRIORITY_NEW_REGION = 10
PRIORITY_REACTIVATED_REGION = 10
PRIORITY_EXISTING_REGION = 50


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _norm(name: str) -> str:
    return " ".join(str(name).strip().casefold().split())


def relationship_key(source: str, target: str) -> str:
    return json.dumps([_norm(source), _norm(target)], ensure_ascii=False, separators=(",", ":"))


def job_id(job_type: str, *, region: str | None = None) -> str:
    if job_type == JOB_DUMP_DISCOVERY:
        return "dump_discovery"
    if region is None:
        raise ValueError("region job requires region")
    digest = hashlib.sha256(f"{job_type}\n{_norm(region)}".encode("utf-8")).hexdigest()[:16]
    return f"{job_type}:{digest}"


def empty_meta() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_by": "refresh_engine",
        "generated_at": utc_now(),
        "last_successful_update": None,
        "bootstrap": None,
        "dump": {
            "last_checked_at": None,
            "last_modified": None,
            "etag": None,
            "last_validated_at": None,
            "validation_status": "unknown",
            "source_sha256": None,
            "version": None,
        },
        "regions": {},
    }


def empty_history() -> dict[str, Any]:
    return {"schema_version": 1, "relationships": {}}


def empty_queue() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "updated_at": utc_now(),
        "active_job_id": None,
        "jobs": [],
    }


def ensure_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return empty_meta()
    out = meta
    out.setdefault("schema_version", 1)
    out.setdefault("regions", {})
    out.setdefault("dump", {})
    dump = out["dump"]
    if not isinstance(dump, dict):
        dump = {}
        out["dump"] = dump
    dump.setdefault("last_checked_at", None)
    dump.setdefault("last_modified", None)
    dump.setdefault("etag", None)
    dump.setdefault("last_validated_at", None)
    dump.setdefault("validation_status", "unknown")
    dump.setdefault("source_sha256", None)
    dump.setdefault("version", None)
    return out


def ensure_history(history: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(history, dict):
        return empty_history()
    out = history
    out.setdefault("schema_version", 1)
    out.setdefault("relationships", {})
    if not isinstance(out.get("relationships"), dict):
        out["relationships"] = {}
    return out


def ensure_queue(queue: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(queue, dict):
        return empty_queue()
    out = queue
    out.setdefault("schema_version", 1)
    out.setdefault("updated_at", utc_now())
    out.setdefault("active_job_id", None)
    out.setdefault("jobs", [])
    if not isinstance(out.get("jobs"), list):
        out["jobs"] = []
    return out


def ensure_region_meta(meta: dict[str, Any], region: str) -> dict[str, Any]:
    regions = meta.setdefault("regions", {})
    rec = regions.get(region)
    if not isinstance(rec, dict):
        rec = {}
        regions[region] = rec
    rec.setdefault("status", "active")
    rec.setdefault("status_source", "unknown")
    rec.setdefault("last_seen_in_world_list", None)
    rec.setdefault("last_missing_from_dump_at", None)
    rec.setdefault("inactive_since", None)
    rec.setdefault("reactivated_at", None)
    rec.setdefault("last_successful_embassy_check", None)
    rec.setdefault("last_embassy_check_at", None)
    rec.setdefault("last_error", None)
    rec.setdefault("attempt_count", 0)
    return rec


def _job_sort_key(job: Mapping[str, Any]) -> tuple:
    return (
        int(job.get("priority", 9999)),
        str(job.get("available_at") or ""),
        str(job.get("created_at") or ""),
        str(job.get("id") or ""),
    )


def recover_abandoned_jobs(queue: dict[str, Any], *, now: str | None = None) -> list[str]:
    """Return in_progress jobs to pending.

    Must be called under single-worker ownership.
    """
    now = now or utc_now()
    recovered: list[str] = []
    queue["active_job_id"] = None
    for job in queue.get("jobs", []):
        if job.get("status") == STATUS_IN_PROGRESS:
            job["status"] = STATUS_PENDING
            job["updated_at"] = now
            job["available_at"] = now
            job["last_error"] = job.get("last_error") or "recovered_after_worker_crash"
            job["recovered_from_crash"] = True
            recovered.append(str(job.get("id")))
    if recovered:
        queue["updated_at"] = now
    return recovered


def upsert_job(
    queue: dict[str, Any],
    *,
    job_type: str,
    region: str | None = None,
    priority: int,
    now: str | None = None,
    available_at: str | None = None,
) -> dict[str, Any]:
    now = now or utc_now()
    jid = job_id(job_type, region=region)
    jobs = queue.setdefault("jobs", [])
    for job in jobs:
        if job.get("id") != jid:
            continue
        if job.get("status") in {STATUS_PENDING, STATUS_IN_PROGRESS}:
            job["priority"] = min(int(job.get("priority", priority)), priority)
            if region and not job.get("region"):
                job["region"] = region
            job["updated_at"] = now
            return job
        if job.get("status") == STATUS_FAILED:
            job["status"] = STATUS_PENDING
            job["priority"] = min(int(job.get("priority", priority)), priority)
            job["updated_at"] = now
            job["available_at"] = available_at or now
            job["last_error"] = None
            return job
        return job

    job = {
        "id": jid,
        "type": job_type,
        "region": region,
        "status": STATUS_PENDING,
        "priority": priority,
        "attempt_count": 0,
        "created_at": now,
        "updated_at": now,
        "available_at": available_at or now,
        "last_error": None,
        "last_result": None,
    }
    jobs.append(job)
    queue["updated_at"] = now
    return job


def mark_job_in_progress(queue: dict[str, Any], job: dict[str, Any], *, now: str | None = None) -> None:
    now = now or utc_now()
    job["status"] = STATUS_IN_PROGRESS
    job["updated_at"] = now
    job["started_at"] = now
    job["attempt_count"] = int(job.get("attempt_count", 0)) + 1
    queue["active_job_id"] = job.get("id")
    queue["updated_at"] = now


def mark_job_completed(queue: dict[str, Any], job: dict[str, Any], *, now: str | None = None, result: Any = None) -> None:
    now = now or utc_now()
    job["status"] = STATUS_COMPLETED
    job["updated_at"] = now
    job["completed_at"] = now
    job["last_error"] = None
    job["last_result"] = result
    queue["active_job_id"] = None
    queue["updated_at"] = now


def mark_job_failed(
    queue: dict[str, Any],
    job: dict[str, Any],
    *,
    error: str,
    now: str | None = None,
    backoff_seconds: int = 300,
) -> None:
    now = now or utc_now()
    job["status"] = STATUS_FAILED
    job["updated_at"] = now
    job["failed_at"] = now
    job["last_error"] = error
    dt = parse_utc(now) or datetime.now(timezone.utc)
    job["available_at"] = (dt + timedelta(seconds=max(0, backoff_seconds))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    queue["active_job_id"] = None
    queue["updated_at"] = now


def select_next_job(queue: dict[str, Any], *, now: str | None = None) -> dict[str, Any] | None:
    now_dt = parse_utc(now or utc_now()) or datetime.now(timezone.utc)
    candidates = []
    for job in queue.get("jobs", []):
        if job.get("status") != STATUS_PENDING:
            continue
        available_at = parse_utc(job.get("available_at"))
        if available_at is not None and available_at > now_dt:
            continue
        candidates.append(job)
    if not candidates:
        return None
    candidates.sort(key=_job_sort_key)
    return candidates[0]


def queue_counts(queue: dict[str, Any]) -> dict[str, int]:
    counts = {STATUS_PENDING: 0, STATUS_IN_PROGRESS: 0, STATUS_COMPLETED: 0, STATUS_FAILED: 0}
    for job in queue.get("jobs", []):
        status = str(job.get("status"))
        if status in counts:
            counts[status] += 1
    counts["total"] = len(queue.get("jobs", []))
    return counts


def _ensure_history_record(history: dict[str, Any], source: str, target: str) -> dict[str, Any]:
    relationships = history.setdefault("relationships", {})
    key = relationship_key(source, target)
    rec = relationships.get(key)
    if not isinstance(rec, dict):
        rec = {
            "source": source,
            "target": target,
            "source_key": _norm(source),
            "target_key": _norm(target),
            "episodes": [],
            "currently_removed": False,
        }
        relationships[key] = rec
    rec.setdefault("episodes", [])
    rec.setdefault("currently_removed", False)
    # Preserve latest observed casing, but keep direction.
    rec["source"] = source
    rec["target"] = target
    rec["source_key"] = _norm(source)
    rec["target_key"] = _norm(target)
    return rec


def record_embassy_removal(history: dict[str, Any], source: str, target: str, *, now: str | None = None) -> bool:
    now = now or utc_now()
    rec = _ensure_history_record(history, source, target)
    if rec.get("currently_removed"):
        return False
    rec.setdefault("episodes", []).append({"removed_at": now, "restored_at": None, "reason": "missing_from_api"})
    rec["currently_removed"] = True
    rec["updated_at"] = now
    return True


def record_embassy_reactivation(history: dict[str, Any], source: str, target: str, *, now: str | None = None) -> bool:
    now = now or utc_now()
    rec = _ensure_history_record(history, source, target)
    if not rec.get("currently_removed"):
        return False
    episodes = rec.setdefault("episodes", [])
    for episode in reversed(episodes):
        if episode.get("restored_at") is None:
            episode["restored_at"] = now
            rec["currently_removed"] = False
            rec["updated_at"] = now
            return True
    rec["currently_removed"] = False
    rec["updated_at"] = now
    return False


def apply_embassy_refresh_result(
    data: dict[str, list[str]],
    meta: dict[str, Any],
    history: dict[str, Any],
    *,
    region: str,
    embassies: list[str],
    now: str | None = None,
) -> dict[str, Any]:
    """Apply an API embassy list to current data and directional history."""
    now = now or utc_now()
    region_rec = ensure_region_meta(meta, region)

    old_list = list(data.get(region, []))
    old_by_norm = {_norm(name): name for name in old_list if isinstance(name, str) and name.strip()}
    new_by_norm: dict[str, str] = {}
    for name in embassies:
        if not isinstance(name, str):
            continue
        cleaned = name.strip()
        if not cleaned:
            continue
        key = _norm(cleaned)
        if key and key not in new_by_norm:
            new_by_norm[key] = cleaned

    removed = [old_by_norm[k] for k in old_by_norm.keys() - new_by_norm.keys()]
    added = [new_by_norm[k] for k in new_by_norm.keys() - old_by_norm.keys()]
    reactivated: list[str] = []
    newly_removed: list[str] = []

    for target in removed:
        if record_embassy_removal(history, region, target, now=now):
            newly_removed.append(target)
    for target in added:
        if record_embassy_reactivation(history, region, target, now=now):
            reactivated.append(target)

    merged: list[str] = []
    seen: set[str] = set()
    for name in old_list:
        key = _norm(name)
        if key in new_by_norm and key not in seen:
            merged.append(old_by_norm.get(key, name))
            seen.add(key)
    for key, name in new_by_norm.items():
        if key not in seen:
            merged.append(name)
            seen.add(key)

    data[region] = merged
    region_rec["last_embassy_check_at"] = now
    region_rec["last_successful_embassy_check"] = now
    region_rec["last_error"] = None
    region_rec["attempt_count"] = int(region_rec.get("attempt_count", 0)) + 1
    return {
        "region": region,
        "removed": removed,
        "added": added,
        "reactivated": reactivated,
        "newly_removed": newly_removed,
        "current_count": len(merged),
    }


def apply_dump_reconciliation_result(
    *,
    dump: DumpValidationResult,
    data: dict[str, list[str]],
    meta: dict[str, Any],
    queue: dict[str, Any],
    history: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Apply a validated dump result. Never call for not_modified/invalid dumps."""
    if dump.status != "ok":
        raise ValueError("dump reconciliation requires a validated ok dump result")

    now = now or utc_now()
    meta = ensure_meta(meta)
    queue = ensure_queue(queue)
    if history is not None:
        ensure_history(history)

    known_regions = list(data.keys())
    inactive_regions = [
        name for name, rec in meta.get("regions", {}).items()
        if isinstance(rec, dict) and rec.get("status") == "inactive"
    ]
    for name in meta.get("regions", {}):
        if name not in data:
            known_regions.append(name)

    recon = evaluate_dump_reconciliation(
        dump_regions=dump.regions,
        known_regions=known_regions,
        inactive_regions=inactive_regions,
    )

    meta["dump"].update(
        {
            "last_checked_at": now,
            "last_modified": dump.last_modified,
            "etag": dump.etag,
            "last_validated_at": now,
            "validation_status": "ok",
            "source_sha256": dump.dump_sha256,
            "version": dump.api_version,
        }
    )

    for name in recon.active_regions:
        rec = ensure_region_meta(meta, name)
        rec["last_seen_in_world_list"] = now
        if rec.get("status") != "active":
            rec["status"] = "active"
        data.setdefault(name, [])

    for name in recon.new_regions:
        rec = ensure_region_meta(meta, name)
        rec["status"] = "active"
        rec["status_source"] = "dump_discovery"
        rec["last_seen_in_world_list"] = now
        data.setdefault(name, [])
        upsert_job(queue, job_type=JOB_REFRESH_REGION, region=name, priority=PRIORITY_NEW_REGION, now=now)

    for name in recon.reappeared_regions:
        rec = ensure_region_meta(meta, name)
        rec["status"] = "active"
        rec["status_source"] = "dump_discovery"
        rec["last_seen_in_world_list"] = now
        rec["reactivated_at"] = now
        rec["inactive_since"] = None
        data.setdefault(name, [])  # preserve existing
        upsert_job(queue, job_type=JOB_REFRESH_REGION, region=name, priority=PRIORITY_REACTIVATED_REGION, now=now)

    for name in recon.missing_regions:
        rec = ensure_region_meta(meta, name)
        rec["status"] = "inactive"
        rec["status_source"] = "dump_discovery"
        rec["last_missing_from_dump_at"] = now
        rec["inactive_since"] = rec.get("inactive_since") or now
        # Preserve data and history; do not enqueue refresh.

    queue["updated_at"] = now
    meta["generated_at"] = now
    return {
        "new_regions": list(recon.new_regions),
        "missing_regions": list(recon.missing_regions),
        "reappeared_regions": list(recon.reappeared_regions),
        "active_regions": list(recon.active_regions),
    }


def record_dump_not_modified(meta: dict[str, Any], dump: DumpValidationResult, *, now: str | None = None) -> None:
    now = now or utc_now()
    meta = ensure_meta(meta)
    meta["dump"].update(
        {
            "last_checked_at": now,
            "last_modified": dump.last_modified or meta["dump"].get("last_modified"),
            "etag": dump.etag or meta["dump"].get("etag"),
            "validation_status": "not_modified",
            "source_sha256": dump.dump_sha256 or meta["dump"].get("source_sha256"),
            "version": dump.api_version or meta["dump"].get("version"),
        }
    )
    meta["generated_at"] = now


class RefreshManager:
    """Single-worker refresh coordinator using committed generations."""

    def __init__(self, store: GenerationStore):
        self.store = store

    def _load_state(self) -> tuple[dict[str, list[str]], dict[str, Any], dict[str, Any], dict[str, Any], int | None]:
        snapshot = self.store.load_latest()
        data = snapshot.read_json(DATA_FILE)
        meta = ensure_meta(snapshot.read_json(META_FILE))
        history = ensure_history(snapshot.read_json(HISTORY_FILE))
        queue = ensure_queue(snapshot.read_json(QUEUE_FILE))
        return data, meta, history, queue, snapshot.generation_id

    def _commit_state(self, *, data, meta, history, queue, source, change_summary, parent_generation_id):
        files = {
            DATA_FILE: encode_json(data),
            META_FILE: encode_json(meta),
            HISTORY_FILE: encode_json(history),
            QUEUE_FILE: encode_json(queue),
        }
        return self.store.commit(
            files,
            source=source,
            change_summary=change_summary,
            parent_generation_id=parent_generation_id,
        )

    def recover_queue(self, *, now: str | None = None):
        with refresh_worker_lock(self.store.root):
            data, meta, history, queue, parent = self._load_state()
            recovered = recover_abandoned_jobs(queue, now=now)
            if not recovered:
                return {"recovered": [], "generation_id": parent}
            snap = self._commit_state(
                data=data,
                meta=meta,
                history=history,
                queue=queue,
                source={"kind": "queue_recovery"},
                change_summary={"recovered_in_progress_jobs": recovered},
                parent_generation_id=parent,
            )
            return {"recovered": recovered, "generation_id": snap.generation_id}

    def apply_dump_result(self, dump: DumpValidationResult, *, now: str | None = None):
        with refresh_worker_lock(self.store.root):
            data, meta, history, queue, parent = self._load_state()
            if dump.status == "not_modified":
                record_dump_not_modified(meta, dump, now=now)
                snap = self._commit_state(
                    data=data,
                    meta=meta,
                    history=history,
                    queue=queue,
                    source={"kind": "dump_not_modified", "url": dump.url},
                    change_summary={"dump_status": "not_modified"},
                    parent_generation_id=parent,
                )
                return {"status": "not_modified", "generation_id": snap.generation_id}

            summary = apply_dump_reconciliation_result(
                dump=dump,
                data=data,
                meta=meta,
                queue=queue,
                history=history,
                now=now,
            )
            snap = self._commit_state(
                data=data,
                meta=meta,
                history=history,
                queue=queue,
                source={
                    "kind": "dump_reconciliation",
                    "url": dump.url,
                    "dump_sha256": dump.dump_sha256,
                    "api_version": dump.api_version,
                },
                change_summary=summary,
                parent_generation_id=parent,
            )
            summary["generation_id"] = snap.generation_id
            summary["status"] = "ok"
            return summary

    def enqueue_region_refresh(self, region: str, *, priority: int = PRIORITY_EXISTING_REGION, now: str | None = None):
        with refresh_worker_lock(self.store.root):
            data, meta, history, queue, parent = self._load_state()
            upsert_job(queue, job_type=JOB_REFRESH_REGION, region=region, priority=priority, now=now)
            snap = self._commit_state(
                data=data,
                meta=meta,
                history=history,
                queue=queue,
                source={"kind": "enqueue_region_refresh", "region": region},
                change_summary={"enqueued_region": region, "priority": priority},
                parent_generation_id=parent,
            )
            return {"region": region, "generation_id": snap.generation_id}

    def run_next_region_job(self, *, fetch_embassies, now: str | None = None):
        """Run one pending region refresh job.

        ``fetch_embassies(region)`` must return a list of embassy names and must
        raise on any failure. Failures never mutate current data/history.
        """
        with refresh_worker_lock(self.store.root):
            return self._run_next_region_job_locked(fetch_embassies=fetch_embassies, now=now)

    def _run_next_region_job_locked(self, *, fetch_embassies, now: str | None = None):
        data, meta, history, queue, parent = self._load_state()
        recovered = recover_abandoned_jobs(queue, now=now)
        job = select_next_job(queue, now=now)
        if job is None:
            if recovered:
                snap = self._commit_state(
                    data=data,
                    meta=meta,
                    history=history,
                    queue=queue,
                    source={"kind": "queue_recovery"},
                    change_summary={"recovered_in_progress_jobs": recovered},
                    parent_generation_id=parent,
                )
                return {"status": "idle", "recovered": recovered, "generation_id": snap.generation_id}
            return {"status": "idle", "recovered": recovered, "generation_id": parent}

        if job.get("type") != JOB_REFRESH_REGION:
            return {"status": "unsupported_job", "job_id": job.get("id")}

        mark_job_in_progress(queue, job, now=now)
        in_progress_snap = self._commit_state(
            data=data,
            meta=meta,
            history=history,
            queue=queue,
            source={"kind": "job_started", "job_id": job.get("id")},
            change_summary={"job_started": job.get("id")},
            parent_generation_id=parent,
        )
        region = str(job.get("region"))
        try:
            embassies = fetch_embassies(region)
            result = apply_embassy_refresh_result(
                data, meta, history, region=region, embassies=list(embassies), now=now
            )
            mark_job_completed(queue, job, now=now, result=result)
            snap = self._commit_state(
                data=data,
                meta=meta,
                history=history,
                queue=queue,
                source={"kind": "region_refresh", "region": region},
                change_summary={"region_refresh": result},
                parent_generation_id=in_progress_snap.generation_id,
            )
            return {
                "status": "completed",
                "job_id": job.get("id"),
                "result": result,
                "recovered": recovered,
                "generation_id": snap.generation_id,
            }
        except Exception as exc:
            # Reload committed in-progress state and only mark failure metadata.
            data2, meta2, history2, queue2, _ = self._load_state()
            queue2 = ensure_queue(queue2)
            meta2 = ensure_meta(meta2)
            history2 = ensure_history(history2)
            job2 = None
            for candidate in queue2.get("jobs", []):
                if candidate.get("id") == job.get("id"):
                    job2 = candidate
                    break
            if job2 is None:
                job2 = job
                queue2.setdefault("jobs", []).append(job2)
            mark_job_failed(queue2, job2, error=str(exc), now=now)
            region_rec = ensure_region_meta(meta2, region)
            region_rec["last_error"] = str(exc)
            region_rec["last_embassy_check_at"] = now or utc_now()
            snap = self._commit_state(
                data=data2,
                meta=meta2,
                history=history2,
                queue=queue2,
                source={"kind": "region_refresh_failed", "region": region},
                change_summary={"region_refresh_failed": region, "error": str(exc)},
                parent_generation_id=in_progress_snap.generation_id,
            )
            return {
                "status": "failed",
                "job_id": job.get("id"),
                "error": str(exc),
                "recovered": recovered,
                "generation_id": snap.generation_id,
            }

    def run_region_queue(
        self,
        *,
        fetch_embassies,
        now: str | None = None,
        limit: int | None = None,
        on_progress=None,
    ):
        """Process pending region refresh jobs under a single worker lock.

        This prevents multiple independent workers from running concurrently.
        ``on_progress`` (if provided) is called after each job attempt with a
        JSON-safe progress dict; it runs inside the worker lock/loop.
        """
        if limit is not None and limit < 0:
            raise ValueError("limit must not be negative")
        results: list[dict[str, Any]] = []

        def emit(payload: dict[str, Any]) -> None:
            if on_progress is None:
                return
            try:
                on_progress(payload)
            except Exception:
                # Progress reporting must not break refresh execution.
                return

        with refresh_worker_lock(self.store.root):
            processed = 0
            while True:
                if limit is not None and processed >= limit:
                    break
                result = self._run_next_region_job_locked(fetch_embassies=fetch_embassies, now=now)
                results.append(result)
                status = result.get("status")
                if status in {"completed", "failed"}:
                    processed += 1
                emit(
                    {
                        "status": status,
                        "processed": processed,
                        "completed": sum(1 for r in results if r.get("status") == "completed"),
                        "failed": sum(1 for r in results if r.get("status") == "failed"),
                        "last_result": result,
                        "queue_counts": queue_counts(self._load_state()[3]),
                    }
                )
                if status == "idle":
                    break
                if status in {"completed", "failed"}:
                    continue
                # unsupported job or other non-terminal state: stop to avoid loops.
                break
        return {
            "processed": sum(1 for r in results if r.get("status") in {"completed", "failed"}),
            "completed": sum(1 for r in results if r.get("status") == "completed"),
            "failed": sum(1 for r in results if r.get("status") == "failed"),
            "results": results,
            "queue_counts": queue_counts(self._load_state()[3]) if results else None,
        }
