import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from embassy_state import generation
from embassy_state.generation import (
    COMMITTED_MARKER,
    DATA_FILE,
    GENERATION_DIR_NAME,
    HISTORY_FILE,
    MANIFEST_FILE,
    META_FILE,
    QUEUE_FILE,
    STAGING_DIR_NAME,
    GenerationStore,
    GenerationValidationError,
    LegacyDataError,
    NoCommittedGenerationError,
    NoValidGenerationError,
    encode_json,
    sha256_bytes,
    writer_lock,
)


def commit_files(data=None):
    payload = data or {"Alpha": ["Beta"], "Beta": ["Alpha"]}
    return {
        DATA_FILE: encode_json(payload),
        META_FILE: encode_json({"schema_version": 1}),
        HISTORY_FILE: encode_json({"schema_version": 1, "relationships": {}}),
        QUEUE_FILE: encode_json({"schema_version": 1, "jobs": []}),
    }


def test_bootstrap_creates_valid_generation_without_modifying_legacy_files(tmp_path):
    root = tmp_path / "state"
    legacy = tmp_path / "embassy_data.json"
    updated = tmp_path / "embassy_data.updated"
    backup = tmp_path / "embassy_data.json.bak"

    original_data = encode_json({"Alpha": ["Beta"], "Beta": ["Alpha"], "Gamma": []})
    original_updated = b"2025-10-21T10:54:31.459717Z\n"
    original_backup = encode_json({"Alpha": ["Beta"]})
    legacy.write_bytes(original_data)
    updated.write_bytes(original_updated)
    backup.write_bytes(original_backup)

    store = GenerationStore(root)
    snapshot = store.bootstrap_from_legacy(legacy, updated)

    assert snapshot.generation_id == 1
    assert snapshot.path.name == "gen-000001"
    assert (snapshot.path / COMMITTED_MARKER).is_file()
    assert snapshot.read_json(DATA_FILE) == json.loads(original_data.decode("utf-8"))

    manifest = snapshot.manifest
    assert manifest["source"]["kind"] == "legacy_bootstrap"
    assert manifest["source"]["legacy_data"]["sha256"] == sha256_bytes(original_data)
    assert manifest["source"]["original_files_modified"] is False

    marker = json.loads((snapshot.path / COMMITTED_MARKER).read_text(encoding="utf-8"))
    assert marker["generation_id"] == 1
    assert marker["generation_name"] == "gen-000001"

    meta = snapshot.read_json(META_FILE)
    assert meta["schema_version"] == 1
    assert meta["last_successful_update"] == "2025-10-21T10:54:31.459717Z"
    assert meta["regions"]["Alpha"]["status"] == "active"

    assert legacy.read_bytes() == original_data
    assert updated.read_bytes() == original_updated
    assert backup.read_bytes() == original_backup


def test_bootstrap_is_idempotent_and_detects_changed_legacy_data(tmp_path):
    root = tmp_path / "state"
    legacy = tmp_path / "embassy_data.json"
    updated = tmp_path / "embassy_data.updated"
    legacy.write_bytes(encode_json({"Alpha": ["Beta"]}))
    updated.write_bytes(b"2025-10-21T10:54:31.459717Z\n")

    store = GenerationStore(root)
    first = store.bootstrap_from_legacy(legacy, updated)
    second = store.bootstrap_from_legacy(legacy, updated)

    assert second.generation_id == first.generation_id
    assert len(list((root / GENERATION_DIR_NAME).iterdir())) == 1

    legacy.write_bytes(encode_json({"Alpha": ["Beta", "Gamma"]}))
    with pytest.raises(LegacyDataError):
        store.bootstrap_from_legacy(legacy, updated)


def test_invalid_legacy_data_rejected_without_creating_generation(tmp_path):
    root = tmp_path / "state"
    legacy = tmp_path / "embassy_data.json"
    legacy.write_bytes(encode_json({"Alpha": ["Beta", 3]}))

    store = GenerationStore(root)
    with pytest.raises(LegacyDataError):
        store.bootstrap_from_legacy(legacy)

    assert not (root / GENERATION_DIR_NAME).exists()


def test_load_latest_raises_when_no_committed_generation_exists(tmp_path):
    store = GenerationStore(tmp_path / "state")
    with pytest.raises(NoCommittedGenerationError):
        store.load_latest()


def test_commit_creates_new_generation_and_loader_selects_newest(tmp_path):
    store = GenerationStore(tmp_path / "state")
    first = store.commit(commit_files())
    second = store.commit(
        commit_files({"Alpha": ["Beta", "Gamma"], "Beta": ["Alpha"]}),
        parent_generation_id=first.generation_id,
    )

    assert first.generation_id == 1
    assert second.generation_id == 2
    assert second.manifest["parent_generation_id"] == 1
    assert store.load_latest().generation_id == 2
    assert store.load_generation(1).generation_id == 1
    assert [item.generation_id for item in store.list_generations()] == [1, 2]


def test_hash_mismatch_in_newest_generation_falls_back_to_prior_generation(tmp_path):
    store = GenerationStore(tmp_path / "state")
    first = store.commit(commit_files())
    second = store.commit(
        commit_files({"Alpha": ["Gamma"]}), parent_generation_id=first.generation_id
    )

    (second.path / DATA_FILE).write_bytes(encode_json({"tampered": []}))

    loaded = store.load_latest()
    assert loaded.generation_id == 1
    assert loaded.read_json(DATA_FILE) == json.loads(
        commit_files()[DATA_FILE].decode("utf-8")
    )
    assert [item.generation_id for item in store.list_generations()] == [1]


def test_missing_committed_marker_is_ignored(tmp_path):
    store = GenerationStore(tmp_path / "state")
    first = store.commit(commit_files())
    second = store.commit(
        commit_files({"Alpha": ["Gamma"]}), parent_generation_id=first.generation_id
    )

    (second.path / COMMITTED_MARKER).unlink()

    assert store.load_latest().generation_id == 1


def test_unexpected_file_in_generation_makes_it_invalid(tmp_path):
    store = GenerationStore(tmp_path / "state")
    snapshot = store.commit(commit_files())
    (snapshot.path / "notes.txt").write_text("unexpected", encoding="utf-8")

    with pytest.raises(NoValidGenerationError):
        store.load_latest()


def test_staging_is_ignored_and_can_be_cleaned(tmp_path):
    store = GenerationStore(tmp_path / "state")
    first = store.commit(commit_files())

    staging_root = tmp_path / "state" / STAGING_DIR_NAME
    orphan = staging_root / "gen-000002-orphan"
    shutil.copytree(first.path, orphan)
    manifest = json.loads((orphan / MANIFEST_FILE).read_text(encoding="utf-8"))
    manifest["generation_id"] = 2
    manifest["generation_name"] = "gen-000002"
    (orphan / MANIFEST_FILE).write_bytes(encode_json(manifest))
    marker = json.loads((orphan / COMMITTED_MARKER).read_text(encoding="utf-8"))
    marker["generation_id"] = 2
    marker["generation_name"] = "gen-000002"
    (orphan / COMMITTED_MARKER).write_bytes(encode_json(marker))

    assert store.load_latest().generation_id == 1
    assert store.cleanup_staging() == ["gen-000002-orphan"]
    assert not any(staging_root.iterdir())

    second = store.commit(
        commit_files({"Alpha": ["Gamma"]}), parent_generation_id=first.generation_id
    )
    assert second.generation_id == 2
    assert store.load_latest().generation_id == 2


def test_validation_failure_does_not_write_marker_or_generation(tmp_path, monkeypatch):
    store = GenerationStore(tmp_path / "state")

    def fail_validation(*args, **kwargs):
        raise GenerationValidationError("synthetic validation failure")

    monkeypatch.setattr(generation, "_validate_generation_dir", fail_validation)

    with pytest.raises(GenerationValidationError):
        store.commit(commit_files())

    generations_root = tmp_path / "state" / GENERATION_DIR_NAME
    assert not generations_root.exists() or not any(generations_root.iterdir())
    staging_root = tmp_path / "state" / STAGING_DIR_NAME
    assert not any(staging_root.iterdir())


def test_snapshot_revalidates_files_on_read(tmp_path):
    store = GenerationStore(tmp_path / "state")
    snapshot = store.commit(commit_files())

    (snapshot.path / DATA_FILE).write_bytes(encode_json({"tampered": []}))

    with pytest.raises(GenerationValidationError):
        snapshot.read_json(DATA_FILE)


def test_writer_lock_blocks_a_second_writer(tmp_path):
    root = tmp_path / "state"

    with writer_lock(root, timeout=0.05):
        with pytest.raises(TimeoutError):
            with writer_lock(root, timeout=0.05):
                pass


def test_writer_lock_blocks_across_processes(tmp_path):
    root = tmp_path / "state"
    repo_root = Path(__file__).resolve().parents[1]
    code = textwrap.dedent(
        """
        import sys
        from embassy_state.generation import writer_lock

        root = sys.argv[1]
        timeout = float(sys.argv[2])
        try:
            with writer_lock(root, timeout=timeout):
                pass
        except TimeoutError:
            raise SystemExit(2)
        raise SystemExit(0)
        """
    )

    with writer_lock(root, timeout=1):
        blocked = subprocess.run(
            [sys.executable, "-c", code, str(root), "0.1"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert blocked.returncode == 2, blocked.stdout + blocked.stderr

    released = subprocess.run(
        [sys.executable, "-c", code, str(root), "1"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert released.returncode == 0, released.stdout + released.stderr
