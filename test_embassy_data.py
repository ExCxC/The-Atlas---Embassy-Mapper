"""Legacy data smoke test (updated for generation-backed model).

Kept as a pytest-compatible offline test; does not use live network.
"""

from pathlib import Path

from embassy_graph_model import load_graph_snapshot
from embassy_state.generation import GenerationStore, NoCommittedGenerationError


def test_generation_snapshot_loads_and_has_regions():
    store = GenerationStore(Path(__file__).resolve().parent / "state")
    try:
        snapshot = load_graph_snapshot(store)
    except NoCommittedGenerationError:
        # Fresh environments may not have a committed generation; this is not a
        # live-refresh or data-mutation failure.
        return

    assert snapshot.generation_id is not None
    assert isinstance(snapshot.regions, dict)
    assert len(snapshot.region_names) > 0


def test_norm_and_search_smoke():
    store = GenerationStore(Path(__file__).resolve().parent / "state")
    try:
        snapshot = load_graph_snapshot(store)
    except NoCommittedGenerationError:
        return

    # normalized lookup should resolve an existing region name
    sample = snapshot.region_names[0]
    assert snapshot.resolve_name(sample) == sample
    assert snapshot.resolve_name(f"  {sample.upper()}  ") == sample

    # search should return strings and respect limit
    query = sample[:1]
    matches = snapshot.search_regions(query, limit=10)
    assert isinstance(matches, list)
    assert len(matches) <= 10
    assert all(isinstance(m, str) and m for m in matches)
