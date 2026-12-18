"""End-to-end refresh orchestration.

This module connects dump validation, queue reconciliation, API fetches, and
GenerationStore commits. It performs live network calls only when explicitly
invoked with a configured NationStatesClient.
"""

from __future__ import annotations

from typing import Any

from embassy_api.client import NationStatesClient
from embassy_api.dump import DumpValidationResult, fetch_and_validate_dump
from embassy_state.generation import GenerationStore
from embassy_state.refresh import RefreshManager


def run_dump_discovery(
    *,
    store: GenerationStore,
    client: NationStatesClient,
    now: str | None = None,
    expected_region_count: int | None = None,
) -> dict[str, Any]:
    """Fetch + validate dump, then apply reconciliation under worker lock."""
    manager = RefreshManager(store)

    # Read metadata for conditional request and plausibility checks.
    try:
        meta = manager._load_state()[1]
    except Exception:
        meta = {}
    dump_meta = meta.get("dump") if isinstance(meta, dict) else {}
    if not isinstance(dump_meta, dict):
        dump_meta = {}

    result = fetch_and_validate_dump(
        client,
        if_modified_since=dump_meta.get("last_modified"),
        etag=dump_meta.get("etag"),
        expected_region_count=expected_region_count,
    )

    applied = manager.apply_dump_result(result, now=now)
    applied["dump_status"] = result.status
    applied["region_count"] = result.region_count
    return applied


def run_region_refresh_queue(
    *,
    store: GenerationStore,
    client: NationStatesClient,
    now: str | None = None,
    limit: int | None = None,
    on_progress=None,
) -> dict[str, Any]:
    manager = RefreshManager(store)
    return manager.run_region_queue(
        fetch_embassies=client.fetch_region_embassies,
        now=now,
        limit=limit,
        on_progress=on_progress,
    )


def run_full_refresh(
    *,
    store: GenerationStore,
    client: NationStatesClient,
    now: str | None = None,
    limit: int | None = None,
    expected_region_count: int | None = None,
    on_progress=None,
) -> dict[str, Any]:
    """Run dump discovery/reconciliation, then process queued region jobs."""
    dump_result = run_dump_discovery(
        store=store,
        client=client,
        now=now,
        expected_region_count=expected_region_count,
    )
    if on_progress is not None:
        try:
            on_progress({"status": "dump_complete", "dump": dump_result})
        except Exception:
            pass
    queue_result = run_region_refresh_queue(
        store=store,
        client=client,
        now=now,
        limit=limit,
        on_progress=on_progress,
    )
    return {
        "dump": dump_result,
        "queue": queue_result,
    }
