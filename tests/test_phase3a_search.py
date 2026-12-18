import pytest

import embassy_dash
from embassy_dash import update_search_options
from embassy_graph_model import load_graph_snapshot
from embassy_state.generation import GenerationStore, encode_json
from embassy_state.refresh import empty_history, empty_meta, empty_queue


def _commit(store, data, meta=None):
    snapshot = store.commit(
        {
            "embassy_data.json": encode_json(data),
            "embassy_meta.json": encode_json(meta or empty_meta()),
            "embassy_history.json": encode_json(empty_history()),
            "refresh_queue.json": encode_json(empty_queue()),
        },
        source={"kind": "test"},
        change_summary={"kind": "test"},
    )
    return snapshot.generation_id


@pytest.fixture()
def isolated_store(tmp_path, monkeypatch):
    """Point the Dash module at a temporary GenerationStore for hermetic tests."""
    store = GenerationStore(tmp_path / "state")
    monkeypatch.setattr(embassy_dash, "_store", store)
    monkeypatch.setattr(embassy_dash, "STATE_DIR", tmp_path / "state")
    embassy_dash.clear_snapshot_cache()
    embassy_dash.clear_generation_ids_cache()
    yield store
    embassy_dash.clear_snapshot_cache()
    embassy_dash.clear_generation_ids_cache()


def _active_meta(names):
    meta = empty_meta()
    for name in names:
        meta["regions"][name] = {"status": "active"}
    return meta


def test_search_callback_finds_walbard_case_insensitively(isolated_store):
    data = {
        "00000 Land of Nod": [],
        "Alpha": ["Beta"],
        "Beta": ["Alpha"],
        "Walbard": ["Alpha"],
        "Walbard Commonwealth": ["Walbard"],
        "The Empire of Walbard": ["Walbard"],
        "Svalbard": [],
    }
    gid = _commit(isolated_store, data, meta=_active_meta(data))

    snap = load_graph_snapshot(isolated_store, generation_id=gid)
    assert snap.resolve_name("walbard") == "Walbard"
    assert "Walbard" in snap.search_regions("walbard", limit=20)

    # Same wiring Dash uses: options are rebuilt from search_value.
    options = update_search_options("walbard", 0, gid, None)
    labels = [o["label"] for o in options]
    assert "Walbard" in labels
    assert "Walbard Commonwealth" in labels
    assert "The Empire of Walbard" in labels
    assert all("walbard" in label.lower() for label in labels)
    assert all(set(o) == {"label", "value"} for o in options)


def test_search_callback_empty_query_returns_no_confusing_defaults(isolated_store):
    data = {"0000000": [], "00000 Land of Nod": [], "Alpha": []}
    gid = _commit(isolated_store, data, meta=_active_meta(data))

    # Typing nothing should not surface arbitrary alphabetical "0..." names.
    assert update_search_options("", 0, gid, None) == []
    assert update_search_options(None, 0, gid, None) == []
    assert update_search_options("   ", 0, gid, None) == []

    # A previously selected value stays visible so the dropdown can render it.
    assert update_search_options("", 0, gid, "Alpha") == [{"label": "Alpha", "value": "Alpha"}]


def test_search_callback_is_case_insensitive(isolated_store):
    data = {"Walbard": [], "Svalbard": []}
    gid = _commit(isolated_store, data, meta=_active_meta(data))
    for query in ("walbard", "Walbard", "WALBARD", " walbard "):
        labels = [o["label"] for o in update_search_options(query, 0, gid, None)]
        assert "Walbard" in labels


def test_generation_ids_are_cached_until_generation_set_changes(isolated_store, monkeypatch):
    data = {"Alpha": [], "Beta": []}
    gid = _commit(isolated_store, data, meta=_active_meta(data))
    assert embassy_dash._generation_ids() == [gid]

    # A second call must not re-validate every generation manifest.
    calls = {"n": 0}
    real_list = embassy_dash.list_generation_ids

    def counting_list(store):
        calls["n"] += 1
        return real_list(store)

    monkeypatch.setattr(embassy_dash, "list_generation_ids", counting_list)
    assert embassy_dash._generation_ids() == [gid]
    assert calls["n"] == 0

    # Committing a new generation changes the directory fingerprint -> re-scan.
    gid2 = _commit(isolated_store, {"Alpha": ["Beta"]}, meta=_active_meta(["Alpha", "Beta"]))
    assert embassy_dash._generation_ids() == [gid, gid2]
    assert calls["n"] == 1


def test_snapshot_cache_reuses_latest_for_explicit_generation(isolated_store, monkeypatch):
    data = {"Walbard": [], "Alpha": ["Walbard"]}
    gid = _commit(isolated_store, data, meta=_active_meta(data))

    calls = {"n": 0}
    real_load = embassy_dash.load_graph_snapshot

    def counting_load(store, generation_id=None):
        calls["n"] += 1
        return real_load(store, generation_id=generation_id)

    monkeypatch.setattr(embassy_dash, "load_graph_snapshot", counting_load)

    latest = embassy_dash.get_snapshot()
    assert calls["n"] == 1
    assert latest.generation_id == gid

    # Explicit numeric ID for the same generation must reuse the cached object
    # instead of re-parsing the (large) generation payload.
    explicit = embassy_dash.get_snapshot(generation_id=gid)
    assert calls["n"] == 1
    assert explicit is latest

    # And the search callback then answers immediately from the shared snapshot.
    labels = [o["label"] for o in update_search_options("walbard", 0, gid, None)]
    assert labels == ["Walbard"]
    assert calls["n"] == 1
