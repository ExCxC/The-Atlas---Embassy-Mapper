from embassy_state.refresh import (
    apply_embassy_refresh_result,
    empty_history,
    empty_meta,
    relationship_key,
)


def test_directional_history_is_preserved():
    data = {"Alpha": ["Beta"], "Beta": ["Alpha"]}
    meta = empty_meta()
    history = empty_history()

    # Alpha drops Beta, but Beta still has Alpha.
    result = apply_embassy_refresh_result(
        data, meta, history, region="Alpha", embassies=[], now="2026-12-17T00:00:00.000000Z"
    )

    assert result["removed"] == ["Beta"]
    assert data["Alpha"] == []
    assert data["Beta"] == ["Alpha"]

    key_ab = relationship_key("Alpha", "Beta")
    key_ba = relationship_key("Beta", "Alpha")
    assert key_ab in history["relationships"]
    assert key_ba not in history["relationships"]
    rec = history["relationships"][key_ab]
    assert rec["source"] == "Alpha"
    assert rec["target"] == "Beta"
    assert rec["currently_removed"] is True
    assert rec["episodes"][0]["removed_at"] == "2026-12-17T00:00:00.000000Z"
    assert rec["episodes"][0]["restored_at"] is None


def test_embassy_reactivation_restores_current_edge_and_preserves_episode():
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    history = empty_history()

    apply_embassy_refresh_result(
        data, meta, history, region="Alpha", embassies=[], now="2026-12-17T00:00:00.000000Z"
    )
    result = apply_embassy_refresh_result(
        data,
        meta,
        history,
        region="Alpha",
        embassies=["Beta"],
        now="2026-12-17T01:00:00.000000Z",
    )

    assert data["Alpha"] == ["Beta"]
    assert result["reactivated"] == ["Beta"]
    rec = history["relationships"][relationship_key("Alpha", "Beta")]
    assert rec["currently_removed"] is False
    assert len(rec["episodes"]) == 1
    assert rec["episodes"][0]["removed_at"] == "2026-12-17T00:00:00.000000Z"
    assert rec["episodes"][0]["restored_at"] == "2026-12-17T01:00:00.000000Z"


def test_reactivation_does_not_duplicate_edges_or_episodes():
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    history = empty_history()

    apply_embassy_refresh_result(data, meta, history, region="Alpha", embassies=[], now="2026-12-17T00:00:00.000000Z")
    apply_embassy_refresh_result(data, meta, history, region="Alpha", embassies=["Beta"], now="2026-12-17T01:00:00.000000Z")
    # Reapplying same current state should not add episodes.
    result = apply_embassy_refresh_result(
        data, meta, history, region="Alpha", embassies=["Beta"], now="2026-12-17T02:00:00.000000Z"
    )

    assert data["Alpha"] == ["Beta"]
    assert result["reactivated"] == []
    rec = history["relationships"][relationship_key("Alpha", "Beta")]
    assert len(rec["episodes"]) == 1
    assert rec["currently_removed"] is False


def test_failure_case_does_not_mutate_history_when_caller_does_not_apply():
    # This documents the contract: callers only apply on successful API parse.
    data = {"Alpha": ["Beta"]}
    meta = empty_meta()
    history = empty_history()
    snapshot = {"data": list(data["Alpha"]), "history": history.copy()}

    # No apply_embassy_refresh_result call happens on failure.
    assert data == {"Alpha": ["Beta"]}
    assert history == snapshot["history"]
