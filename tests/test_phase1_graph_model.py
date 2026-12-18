from embassy_graph_model import (
    back,
    build_graph,
    load_graph_snapshot,
    normalize_state,
    reset,
    select_region,
)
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


def make_store(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {
        "Alpha": ["Beta", "Gamma"],
        "Beta": ["Alpha"],  # mutual with Alpha
        "Gamma": [],        # one-way from Alpha
        "Delta": ["Alpha"],
        "Dormant": ["Alpha"],
    }
    meta = empty_meta()
    meta["regions"] = {
        "Alpha": {"status": "active"},
        "Beta": {"status": "active"},
        "Gamma": {"status": "active"},
        "Delta": {"status": "active"},
        "Dormant": {"status": "inactive", "inactive_since": "2026-01-01T00:00:00.000000Z"},
    }
    history = empty_history()
    # Alpha previously had embassy with Delta (removed), then re-established? represent as removed episode + currently_removed false not necessary;
    # include a removed historical relationship and an active historical record.
    history["relationships"] = {
        '["alpha","delta"]': {
            "source": "Alpha",
            "target": "Delta",
            "source_key": "alpha",
            "target_key": "delta",
            "episodes": [{"removed_at": "2026-01-01T00:00:00.000000Z", "restored_at": "2026-02-01T00:00:00.000000Z"}],
            "currently_removed": False,
        },
        '["alpha","omega"]': {
            "source": "Alpha",
            "target": "Omega",
            "source_key": "alpha",
            "target_key": "omega",
            "episodes": [{"removed_at": "2026-03-01T00:00:00.000000Z", "restored_at": None}],
            "currently_removed": True,
        },
    }
    commit_state(store, data=data, meta=meta, history=history)
    return store


def test_load_graph_snapshot_from_generation_store(tmp_path):
    store = make_store(tmp_path)
    snap = load_graph_snapshot(store)

    assert snap.generation_id == 1
    assert snap.resolve_name(" alpha ") == "Alpha"
    assert snap.get_region("Beta").status == "active"
    assert snap.get_region("Dormant").status == "inactive"
    assert snap.edge_kind("Alpha", "Beta") == "mutual"
    assert snap.edge_kind("Alpha", "Gamma") == "oneway"
    assert snap.edge_kind("Gamma", "Alpha") is None  # direction matters for one-way
    assert len(snap.historical_for_source("Alpha")) == 2


def test_search_select_cumulative_expand_and_back_preserve_expansion(tmp_path):
    store = make_store(tmp_path)
    snap = load_graph_snapshot(store)

    # search
    assert "Alpha" in snap.search_regions("alp")
    assert "Gamma" in snap.search_regions("gam")

    state = select_region(None, "Alpha", snap)
    assert state.focus == "Alpha"
    assert state.expanded == ["Alpha"]
    assert state.history == []

    # selecting another region (e.g. via click) expands cumulatively and records history
    state = select_region(state, "Beta", snap)
    assert state.focus == "Beta"
    assert state.expanded == ["Alpha", "Beta"]
    assert state.history == ["Alpha"]

    # expand a third
    state = select_region(state, "Gamma", snap)
    assert state.focus == "Gamma"
    assert state.expanded == ["Alpha", "Beta", "Gamma"]
    assert state.history == ["Alpha", "Beta"]

    # back moves focus only; expanded graph remains cumulative
    state = back(state, snap)
    assert state.focus == "Beta"
    assert state.expanded == ["Alpha", "Beta", "Gamma"]
    assert state.history == ["Alpha"]

    # back again
    state = back(state, snap)
    assert state.focus == "Alpha"
    assert state.expanded == ["Alpha", "Beta", "Gamma"]
    assert state.history == []

    # back at root is no-op
    state2 = back(state, snap)
    assert state2.focus == "Alpha"
    assert state2.expanded == ["Alpha", "Beta", "Gamma"]


def test_reset_clears_expansion(tmp_path):
    store = make_store(tmp_path)
    snap = load_graph_snapshot(store)
    state = select_region(select_region(None, "Alpha", snap), "Beta", snap)
    cleared = reset(state)
    assert cleared.focus is None
    assert cleared.expanded == []
    assert cleared.history == []


def test_build_graph_filters_mutual_oneway_historical_and_inactive(tmp_path):
    store = make_store(tmp_path)
    snap = load_graph_snapshot(store)
    state = select_region(None, "Alpha", snap)

    graph = build_graph(snap, state, show_mutual=True, show_oneway=True, show_historical=False, include_inactive=True)
    edge_kinds = {(e["source"], e["target"], e["kind"]) for e in graph["edges"]}
    # Alpha-Beta mutual should appear once
    assert ("Alpha", "Beta", "mutual") in edge_kinds or ("Beta", "Alpha", "mutual") in edge_kinds
    assert ("Alpha", "Gamma", "oneway") in edge_kinds
    assert all(k != "historical" and k != "historical_removed" for *_, k in edge_kinds)

    # hide one-way
    graph2 = build_graph(snap, state, show_mutual=True, show_oneway=False, show_historical=False, include_inactive=True)
    kinds2 = {e["kind"] for e in graph2["edges"]}
    assert "oneway" not in kinds2
    assert "mutual" in kinds2

    # show historical edges
    graph3 = build_graph(snap, state, show_mutual=False, show_oneway=False, show_historical=True, include_inactive=True)
    hist_edges = {(e["source"], e["target"], e["kind"]) for e in graph3["edges"]}
    assert ("Alpha", "Delta", "historical") in hist_edges
    assert ("Alpha", "Omega", "historical_removed") in hist_edges

    # inactive filtering: Dormant not in graph unless included; focus remains visible
    state_dormant = select_region(None, "Dormant", snap)
    g_inactive = build_graph(snap, state_dormant, show_mutual=True, show_oneway=True, show_historical=False, include_inactive=True)
    ids = {n["id"] for n in g_inactive["nodes"]}
    assert "Dormant" in ids
    assert "Alpha" in ids  # target shown when inactive included

    g_no_inactive = build_graph(snap, state_dormant, show_mutual=True, show_oneway=True, show_historical=False, include_inactive=False)
    ids2 = {n["id"] for n in g_no_inactive["nodes"]}
    assert "Dormant" in ids2  # focus stays visible
    # Alpha is active so still visible; build a case where target is inactive
    # Add inactive target in separate store test below


def test_inactive_targets_hidden_when_filter_off(tmp_path):
    store = GenerationStore(tmp_path / "state")
    data = {"Alpha": ["Dormant"], "Dormant": []}
    meta = empty_meta()
    meta["regions"] = {
        "Alpha": {"status": "active"},
        "Dormant": {"status": "inactive"},
    }
    commit_state(store, data=data, meta=meta, history=empty_history())
    snap = load_graph_snapshot(store)
    state = select_region(None, "Alpha", snap)

    g = build_graph(snap, state, include_inactive=False, show_mutual=True, show_oneway=True)
    ids = {n["id"] for n in g["nodes"]}
    assert "Alpha" in ids
    assert "Dormant" not in ids

    g2 = build_graph(snap, state, include_inactive=True, show_mutual=True, show_oneway=True)
    ids2 = {n["id"] for n in g2["nodes"]}
    assert "Dormant" in ids2


def test_load_specific_generation(tmp_path):
    store = make_store(tmp_path)
    # commit second generation with change
    snap1 = store.load_latest()
    data = snap1.read_json("embassy_data.json")
    data["Alpha"] = ["Beta"]
    meta = snap1.read_json("embassy_meta.json")
    commit_state(store, data=data, meta=meta, history=snap1.read_json("embassy_history.json"))

    latest = load_graph_snapshot(store)
    first = load_graph_snapshot(store, generation_id=1)
    assert latest.generation_id == 2
    assert first.generation_id == 1
    assert "Gamma" not in latest.get_region("Alpha").embassies
    assert "Gamma" in first.get_region("Alpha").embassies
