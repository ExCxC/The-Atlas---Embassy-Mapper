from time import perf_counter

from embassy_graph_model import build_graph, list_generation_ids, load_graph_snapshot, select_region
from embassy_state.generation import GenerationStore, encode_json
from embassy_state.refresh import empty_history, empty_meta, empty_queue


def commit_state(store, *, data, meta=None, history=None, queue=None):
    return store.commit(
        {
            "embassy_data.json": encode_json(data),
            "embassy_meta.json": encode_json(meta or empty_meta()),
            "embassy_history.json": encode_json(history or empty_history()),
            "refresh_queue.json": encode_json(queue or empty_queue()),
        },
        source={"kind": "test"},
        change_summary={"kind": "test"},
    )


def test_list_generation_ids_and_load_specific_generation(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"], "Beta": ["Alpha"]}
    commit_state(store, data=data)
    data2 = {"Alpha": ["Beta"], "Beta": []}
    commit_state(store, data=data2)

    ids = list_generation_ids(store)
    assert ids == [1, 2]
    snap1 = load_graph_snapshot(store, generation_id=1)
    snap2 = load_graph_snapshot(store, generation_id=2)
    assert snap1.generation_id == 1
    assert snap2.generation_id == 2
    assert snap1.edge_kind("Alpha", "Beta") == "mutual"
    assert snap2.edge_kind("Alpha", "Beta") == "oneway"


def test_snapshot_exposes_status_timestamps_and_historical_episodes(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Beta"], "Beta": ["Alpha"], "Gone": []}
    meta = empty_meta()
    meta["regions"] = {
        "Alpha": {
            "status": "active",
            "status_source": "api_refresh",
            "last_seen_in_world_list": "2026-12-16T00:00:00.000000Z",
            "last_embassy_check_at": "2026-12-17T00:00:00.000000Z",
            "last_successful_embassy_check": "2026-12-17T00:00:00.000000Z",
            "last_error": None,
        },
        "Gone": {
            "status": "inactive",
            "status_source": "dump_discovery",
            "inactive_since": "2026-12-15T00:00:00.000000Z",
            "last_missing_from_dump_at": "2026-12-16T00:00:00.000000Z",
        },
    }
    history = empty_history()
    history["relationships"] = {
        '["alpha","gone"]': {
            "source": "Alpha",
            "target": "Gone",
            "source_key": "alpha",
            "target_key": "gone",
            "currently_removed": True,
            "episodes": [
                {"removed_at": "2026-12-10T00:00:00.000000Z", "restored_at": "2026-12-12T00:00:00.000000Z", "reason": "missing_from_api"},
                {"removed_at": "2026-12-15T00:00:00.000000Z", "restored_at": None, "reason": "missing_from_api"},
            ],
        }
    }
    commit_state(store, data=data, meta=meta, history=history)

    snap = load_graph_snapshot(store)
    alpha = snap.get_region("Alpha")
    gone = snap.get_region("Gone")
    assert alpha.status == "active"
    assert alpha.last_successful_embassy_check == "2026-12-17T00:00:00.000000Z"
    assert gone.status == "inactive"
    assert gone.inactive_since == "2026-12-15T00:00:00.000000Z"

    rels = snap.historical_for_source("Alpha")
    assert len(rels) == 1
    rel = rels[0]
    assert rel.target == "Gone"
    assert rel.currently_removed is True
    assert rel.episodes[0]["removed_at"] == "2026-12-10T00:00:00.000000Z"
    assert rel.episodes[0]["restored_at"] == "2026-12-12T00:00:00.000000Z"
    assert rel.episodes[1]["restored_at"] is None


def test_build_graph_handles_larger_expansion_and_filters(tmp_path):
    # Synthetic but deterministic "larger" graph: 300 nodes around a hub.
    store = GenerationStore(tmp_path / "state")
    data = {"Hub": [f"R{i}" for i in range(300)]}
    meta = empty_meta()
    for i in range(300):
        name = f"R{i}"
        data[name] = ["Hub"] if i % 3 == 0 else ([] if i % 3 == 1 else [f"R{i-1}"])
        meta["regions"][name] = {"status": "inactive" if i % 20 == 0 else "active"}
    meta["regions"]["Hub"] = {"status": "active"}
    history = empty_history()
    # Add some historical edges
    history["relationships"] = {
        f'["hub","r{i}"]': {
            "source": "Hub", "target": f"R{i}", "source_key": "hub", "target_key": f"r{i}",
            "currently_removed": True,
            "episodes": [{"removed_at": "2026-01-01T00:00:00.000000Z", "restored_at": None}],
        }
        for i in range(0, 50, 5)
    }
    commit_state(store, data=data, meta=meta, history=history)
    snap = load_graph_snapshot(store)
    state = select_region(None, "Hub", snap)

    t0 = perf_counter()
    graph = build_graph(snap, state, show_mutual=True, show_oneway=True, show_historical=True, include_inactive=False)
    elapsed = perf_counter() - t0

    # Performance sanity check (generous, offline)
    assert elapsed < 2.0
    node_ids = {n["id"] for n in graph["nodes"]}
    assert "Hub" in node_ids
    # inactive nodes excluded (every 20th)
    assert "R0" not in node_ids
    assert "R1" in node_ids
    # edge kinds present
    kinds = {e["kind"] for e in graph["edges"]}
    assert "mutual" in kinds
    assert "oneway" in kinds
    assert "historical_removed" in kinds

    # include inactive brings them back
    graph2 = build_graph(snap, state, show_mutual=True, show_oneway=True, show_historical=False, include_inactive=True)
    node_ids2 = {n["id"] for n in graph2["nodes"]}
    assert "R0" in node_ids2
    assert elapsed < 2.0
