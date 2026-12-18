"""Offline smoke test for search + graph model (Phase 3A pytest hygiene).

This replaces the old script-style `embassy_dash.data` probe that broke pytest
collection after the Dash app was refactored to generation-backed snapshots.
No live network calls.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from embassy_graph_model import build_graph, load_graph_snapshot, select_region
from embassy_state.generation import GenerationStore, NoCommittedGenerationError


def main() -> int:
    store = GenerationStore(ROOT / "state")
    try:
        snapshot = load_graph_snapshot(store)
    except NoCommittedGenerationError as e:
        print(f"SKIP: no committed generation available: {e}")
        return 0

    names = snapshot.region_names
    assert isinstance(names, list)
    assert len(names) > 0

    query = "b"
    matches = snapshot.search_regions(query, limit=20)
    assert isinstance(matches, list)
    assert len(matches) <= 20
    assert all(isinstance(m, str) and m for m in matches)

    selected = "Brisil" if snapshot.resolve_name("Brisil") else names[0]
    state = select_region(None, selected, snapshot)
    graph = build_graph(snapshot, state, show_mutual=True, show_oneway=True, show_historical=False, include_inactive=True)

    node_ids = {n["id"] for n in graph["nodes"]}
    assert snapshot.resolve_name(selected) in node_ids
    assert isinstance(graph["edges"], list)

    print(
        "OK: search smoke test passed "
        f"(generation={snapshot.generation_id}, regions={len(names)}, query={query!r}, matches={len(matches)}, selected={selected})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
