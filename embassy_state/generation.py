"""Generation-based, multi-file state persistence.

The state store keeps ``embassy_data.json``, ``embassy_meta.json``,
``embassy_history.json``, and ``refresh_queue.json`` together in a single
committed generation. Readers load only one validated generation, so they can
never mix files from different updates.

Commit protocol
---------------

1. Acquire one exclusive writer lock.
2. Create a staging directory under ``state/staging`` (same filesystem as
   ``state/generations``).
3. Write all required files and the manifest into staging and fsync them.
4. Validate the staged files against the manifest.
5. Only after validation succeeds, write the ``COMMITTED`` marker.
6. Validate the marker and the complete staged generation again.
7. Atomically rename the staging directory to
   ``state/generations/gen-000NNN``.

Windows notes
-------------

* ``os.replace`` is used for the directory rename, but the destination must
  not already exist. The writer lock plus generation ID allocation enforces
  that.
* A directory fsync is attempted where supported and deliberately ignored on
  Windows, where opening a directory with ``os.open`` is not supported.
* The lock file contains one byte because Windows region locks require a real
  byte range.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

DATA_FILE = "embassy_data.json"
META_FILE = "embassy_meta.json"
HISTORY_FILE = "embassy_history.json"
QUEUE_FILE = "refresh_queue.json"
MANIFEST_FILE = "manifest.json"
COMMITTED_MARKER = "COMMITTED"
GENERATION_DIR_NAME = "generations"
STAGING_DIR_NAME = "staging"
LOCK_FILE = ".generation.lock"
REFRESH_WORKER_LOCK_FILE = ".refresh-worker.lock"
QUARANTINE_DIR_NAME = "quarantine"

REQUIRED_FILES = (DATA_FILE, META_FILE, HISTORY_FILE, QUEUE_FILE)

MANIFEST_SCHEMA_VERSION = 1
META_SCHEMA_VERSION = 1
HISTORY_SCHEMA_VERSION = 1
QUEUE_SCHEMA_VERSION = 1

_GENERATION_RE = re.compile(r"^gen-(\d{6,})$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


class GenerationError(Exception):
    """Base class for generation-store errors."""


class GenerationValidationError(GenerationError):
    """A generation exists but is incomplete or inconsistent."""


class NoCommittedGenerationError(GenerationError):
    """No committed generation exists."""


class NoValidGenerationError(GenerationError):
    """Committed generations exist, but none validate."""


class CommittedGenerationExistsError(GenerationError):
    """The next generation directory already exists."""


class LegacyDataError(GenerationError):
    """Legacy input data could not be validated or bootstrapped safely."""


@dataclass(frozen=True)
class FileRecord:
    """Manifest record for one file in a generation."""

    sha256: str
    size: int


@dataclass(frozen=True)
class GenerationSnapshot:
    """A validated view of one committed generation."""

    path: Path
    generation_id: int
    manifest: Mapping[str, Any]
    files: Mapping[str, FileRecord]

    def read_bytes(self, logical_name: str) -> bytes:
        """Read one required file and revalidate its hash and size."""
        if logical_name not in self.files:
            raise GenerationValidationError(
                f"{logical_name!r} is not part of generation "
                f"{self.generation_id}"
            )
        path = self.path / logical_name
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise GenerationValidationError(
                f"cannot read {logical_name!r} from generation "
                f"{self.generation_id}: {exc}"
            ) from exc
        record = self.files[logical_name]
        if len(payload) != record.size:
            raise GenerationValidationError(
                f"{logical_name!r} size changed in generation "
                f"{self.generation_id}"
            )
        if sha256_bytes(payload) != record.sha256:
            raise GenerationValidationError(
                f"{logical_name!r} hash changed in generation "
                f"{self.generation_id}"
            )
        return payload

    def read_json(self, logical_name: str) -> Any:
        """Read one required JSON file and revalidate it."""
        payload = self.read_bytes(logical_name)
        try:
            return _parse_json_bytes(payload)
        except (UnicodeDecodeError, ValueError) as exc:
            raise GenerationValidationError(
                f"{logical_name!r} is not valid JSON in generation "
                f"{self.generation_id}"
            ) from exc


class GenerationStore:
    """Read and write generation-based application state."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    def bootstrap_from_legacy(
        self,
        legacy_data_path: str | os.PathLike[str],
        legacy_updated_path: str | os.PathLike[str] | None = None,
        *,
        timeout: float = 30.0,
    ) -> GenerationSnapshot:
        """Create generation 1 from legacy files without modifying them.

        The method is idempotent. If a committed generation was already
        bootstrapped from byte-identical legacy files, that generation is
        returned. If the legacy files changed afterwards, the method fails
        instead of silently creating a second bootstrap generation.
        """
        root = self.root
        legacy_data_path = Path(legacy_data_path)
        if legacy_updated_path is None:
            legacy_updated_path = legacy_data_path.with_suffix(".updated")
        else:
            legacy_updated_path = Path(legacy_updated_path)

        with writer_lock(root, timeout=timeout):
            raw_data = _read_file(legacy_data_path, "legacy data")
            data = _parse_legacy_data(raw_data)
            raw_updated = None
            if legacy_updated_path.is_file():
                raw_updated = _read_file(legacy_updated_path, "legacy timestamp")
            source = _bootstrap_source(
                legacy_data_path, raw_data, legacy_updated_path, raw_updated
            )

            existing = _latest_snapshot_unlocked(root)
            if existing is not None:
                record = existing.manifest.get("source")
                if not isinstance(record, dict) or record.get("kind") != "legacy_bootstrap":
                    raise LegacyDataError(
                        "a committed generation exists but was not created by "
                        "legacy bootstrap"
                    )
                if record.get("legacy_data") != source["legacy_data"]:
                    raise LegacyDataError(
                        "legacy data changed after bootstrap; refusing to "
                        "create a second bootstrap generation"
                    )
                if record.get("legacy_updated") != source["legacy_updated"]:
                    raise LegacyDataError(
                        "legacy timestamp changed after bootstrap; refusing "
                        "to create a second bootstrap generation"
                    )
                return existing

            timestamp = _parse_timestamp_record(source.get("legacy_updated"))
            files = {
                DATA_FILE: raw_data,
                META_FILE: encode_json(_initial_meta(data, timestamp)),
                HISTORY_FILE: encode_json(_initial_history()),
                QUEUE_FILE: encode_json(_initial_queue()),
            }
            change_summary = {
                "bootstrap": True,
                "region_count": len(data),
                "embassy_entry_count": sum(len(value) for value in data.values()),
                "original_files_modified": False,
            }
            return _commit_locked(
                root,
                files,
                source=source,
                change_summary=change_summary,
                parent_generation_id=None,
            )

    def commit(
        self,
        files: Mapping[str, bytes | bytearray | str | os.PathLike[str]],
        *,
        source: Mapping[str, Any] | None = None,
        change_summary: Mapping[str, Any] | None = None,
        parent_generation_id: int | None = None,
        timeout: float = 30.0,
    ) -> GenerationSnapshot:
        """Commit a complete new generation from in-memory file payloads."""
        with writer_lock(self.root, timeout=timeout):
            return _commit_locked(
                self.root,
                files,
                source=source,
                change_summary=change_summary,
                parent_generation_id=parent_generation_id,
            )

    def load_latest(self) -> GenerationSnapshot:
        """Load the newest fully valid committed generation."""
        return _load_latest_unlocked(self.root, raise_on_missing=True)

    def load_generation(self, generation_id: int) -> GenerationSnapshot:
        """Load a specific committed generation by numeric ID."""
        for snapshot in self.list_generations():
            if snapshot.generation_id == generation_id:
                return snapshot
        raise NoValidGenerationError(
            f"generation {generation_id} is not available or is invalid"
        )

    def list_generations(self) -> list[GenerationSnapshot]:
        """List all valid committed generations, oldest first."""
        generations_dir = self.root / GENERATION_DIR_NAME
        if not generations_dir.is_dir():
            return []
        snapshots: list[GenerationSnapshot] = []
        for path in sorted(
            _committed_generation_dirs(self.root), key=_generation_sort_key
        ):
            try:
                snapshots.append(_snapshot_from_dir(path))
            except GenerationValidationError:
                continue
        return snapshots

    def cleanup_staging(self, *, timeout: float = 30.0) -> list[str]:
        """Remove abandoned staging directories under the writer lock."""
        with writer_lock(self.root, timeout=timeout):
            return _cleanup_staging_locked(self.root)


def sha256_bytes(payload: bytes) -> str:
    """Return the lowercase SHA-256 hex digest for ``payload``."""
    return hashlib.sha256(payload).hexdigest()


def encode_json(value: Any) -> bytes:
    """Serialize deterministic, strict JSON used by generated state files."""
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


@contextmanager
def _exclusive_file_lock(
    lock_path: Path, *, timeout: float = 30.0, poll_interval: float = 0.05, name: str
) -> Iterator[Path]:
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)

        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            try:
                _lock_handle(handle)
                acquired = True
                break
            except OSError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for {name}: {lock_path}") from None
                time.sleep(max(0.001, poll_interval))
        yield lock_path
    finally:
        if acquired:
            handle.seek(0)
            try:
                _unlock_handle(handle)
            except OSError:
                pass
        handle.close()


@contextmanager
def writer_lock(
    root: str | os.PathLike[str], *, timeout: float = 30.0, poll_interval: float = 0.05
) -> Iterator[Path]:
    """Acquire the single-writer lock for a state root.

    The lock is process-wide and cross-process on supported platforms. It is
    released automatically when the context exits or the process dies.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / LOCK_FILE
    with _exclusive_file_lock(
        lock_path, timeout=timeout, poll_interval=poll_interval, name="generation writer lock"
    ) as acquired:
        yield acquired


@contextmanager
def refresh_worker_lock(
    root: str | os.PathLike[str], *, timeout: float = 30.0, poll_interval: float = 0.05
) -> Iterator[Path]:
    """Acquire exclusive ownership for a refresh worker.

    This prevents multiple independent refresh workers from running concurrently
    with separate rate limiters. The lock is cross-process and released on exit
    or process death.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / REFRESH_WORKER_LOCK_FILE
    with _exclusive_file_lock(
        lock_path, timeout=timeout, poll_interval=poll_interval, name="refresh worker lock"
    ) as acquired:
        yield acquired


def _lock_handle(handle: Any) -> None:
    if sys.platform == "win32":
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_handle(handle: Any) -> None:
    if sys.platform == "win32":
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_file(path: Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise LegacyDataError(f"cannot read {label} file {path}: {exc}") from exc


def _disallow_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json_bytes(payload: bytes) -> Any:
    return json.loads(payload.decode("utf-8"), parse_constant=_disallow_json_constant)


def _parse_legacy_data(payload: bytes) -> dict[str, list[str]]:
    try:
        parsed = _parse_json_bytes(payload)
    except (UnicodeDecodeError, ValueError) as exc:
        raise LegacyDataError(f"legacy data is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LegacyDataError("legacy data must be a JSON object")
    for region, embassies in parsed.items():
        if not isinstance(region, str):
            raise LegacyDataError("legacy region names must be strings")
        if not isinstance(embassies, list):
            raise LegacyDataError(
                f"legacy embassy list for {region!r} must be an array"
            )
        if any(not isinstance(item, str) for item in embassies):
            raise LegacyDataError(
                f"legacy embassy list for {region!r} must contain only strings"
            )
    return parsed


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(_TIMESTAMP_FORMAT)


def _parse_timestamp_record(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    raw = record.get("parsed_timestamp")
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_timestamp_text(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(_TIMESTAMP_FORMAT)


def _bootstrap_source(
    data_path: Path,
    raw_data: bytes,
    updated_path: Path,
    raw_updated: bytes | None,
) -> dict[str, Any]:
    source: dict[str, Any] = {
        "kind": "legacy_bootstrap",
        "legacy_data": {
            "path": data_path.name,
            "sha256": sha256_bytes(raw_data),
            "size": len(raw_data),
        },
        "legacy_updated": None,
        "original_files_modified": False,
    }
    if raw_updated is not None:
        source["legacy_updated"] = {
            "path": updated_path.name,
            "sha256": sha256_bytes(raw_updated),
            "size": len(raw_updated),
            "parsed_timestamp": _parse_timestamp_text(raw_updated),
        }
    return source


def _initial_meta(data: Mapping[str, list[str]], timestamp: str | None) -> dict[str, Any]:
    regions: dict[str, Any] = {}
    for region in data:
        regions[region] = {
            "status": "active",
            "status_source": "legacy_bootstrap",
            "last_seen_in_world_list": None,
            "last_successful_embassy_check": None,
            "last_error": None,
            "attempt_count": 0,
        }
    return {
        "schema_version": META_SCHEMA_VERSION,
        "generated_by": "legacy_bootstrap",
        "generated_at": _utc_now(),
        "last_successful_update": timestamp,
        "bootstrap": {
            "assumed_all_regions_active": True,
            "source_last_update": timestamp,
        },
        "dump": {
            "last_checked_at": None,
            "last_modified": None,
            "last_validated_at": None,
            "validation_status": "unknown",
            "source_sha256": None,
            "version": None,
        },
        "regions": regions,
    }


def _initial_history() -> dict[str, Any]:
    return {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "relationships": {},
    }


def _initial_queue() -> dict[str, Any]:
    return {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "updated_at": _utc_now(),
        "active_job_id": None,
        "jobs": [],
    }


def _generation_name(generation_id: int) -> str:
    return f"gen-{generation_id:06d}"


def _generation_id_from_name(name: str) -> int | None:
    match = _GENERATION_RE.fullmatch(name)
    if match is None:
        return None
    return int(match.group(1))


def _generation_sort_key(path: Path) -> tuple[int, str]:
    generation_id = _generation_id_from_name(path.name)
    return ((-1 if generation_id is None else generation_id), path.name)


def _committed_generation_dirs(root: Path) -> list[Path]:
    generations_dir = root / GENERATION_DIR_NAME
    if not generations_dir.is_dir():
        return []
    result: list[Path] = []
    for path in generations_dir.iterdir():
        if not path.is_dir() or path.is_symlink():
            continue
        if not (path / COMMITTED_MARKER).is_file():
            continue
        result.append(path)
    return result


def _latest_snapshot_unlocked(root: Path) -> GenerationSnapshot | None:
    for path in sorted(_committed_generation_dirs(root), key=_generation_sort_key, reverse=True):
        try:
            return _snapshot_from_dir(path)
        except GenerationValidationError:
            continue
    return None


def _load_latest_unlocked(root: Path, *, raise_on_missing: bool) -> GenerationSnapshot:
    committed = _committed_generation_dirs(root)
    if not committed:
        if raise_on_missing:
            raise NoCommittedGenerationError(
                f"no committed generation found under {root / GENERATION_DIR_NAME}"
            )
        return None  # type: ignore[return-value]

    errors: list[str] = []
    for path in sorted(committed, key=_generation_sort_key, reverse=True):
        try:
            return _snapshot_from_dir(path)
        except GenerationValidationError as exc:
            errors.append(f"{path.name}: {exc}")

    if raise_on_missing:
        detail = "; ".join(errors) if errors else "no validation details"
        raise NoValidGenerationError(
            f"no valid committed generation under {root / GENERATION_DIR_NAME}: {detail}"
        )
    return None  # type: ignore[return-value]


def _cleanup_staging_locked(root: Path) -> list[str]:
    staging_root = root / STAGING_DIR_NAME
    if not staging_root.exists():
        return []
    removed: list[str] = []
    for path in sorted(staging_root.iterdir(), key=lambda item: item.name):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
            removed.append(path.name)
        else:
            path.unlink()
            removed.append(path.name)
    return removed


def _next_generation_id_locked(root: Path) -> int:
    generations_dir = root / GENERATION_DIR_NAME
    generations_dir.mkdir(parents=True, exist_ok=True)
    highest = 0
    for path in generations_dir.iterdir():
        generation_id = _generation_id_from_name(path.name)
        if generation_id is not None:
            highest = max(highest, generation_id)
    return highest + 1


def _coerce_payload(
    value: bytes | bytearray | str | os.PathLike[str], logical_name: str
) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, (str, os.PathLike)):
        return Path(value).read_bytes()
    raise GenerationValidationError(
        f"unsupported payload type for {logical_name!r}: {type(value).__name__}"
    )


def _write_file_sync(path: Path, payload: bytes) -> None:
    with path.open("wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    """Best-effort directory fsync; Windows does not support this."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _commit_locked(
    root: Path,
    files: Mapping[str, bytes | bytearray | str | os.PathLike[str]],
    *,
    source: Mapping[str, Any] | None,
    change_summary: Mapping[str, Any] | None,
    parent_generation_id: int | None,
) -> GenerationSnapshot:
    _cleanup_staging_locked(root)

    missing = set(REQUIRED_FILES) - set(files)
    extra = set(files) - set(REQUIRED_FILES)
    if missing or extra:
        raise GenerationValidationError(
            "file set mismatch: "
            f"missing={sorted(missing)} extra={sorted(extra)}"
        )

    payloads = {
        name: _coerce_payload(files[name], name) for name in REQUIRED_FILES
    }

    generation_id = _next_generation_id_locked(root)
    generation_name = _generation_name(generation_id)
    generations_dir = root / GENERATION_DIR_NAME
    destination = generations_dir / generation_name
    if destination.exists():
        raise CommittedGenerationExistsError(
            f"generation directory already exists: {destination}"
        )

    staging_root = root / STAGING_DIR_NAME
    staging_root.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f"{generation_name}-", dir=str(staging_root))
    )

    try:
        staging_stat = os.stat(staging)
        generations_stat = os.stat(generations_dir)
        if staging_stat.st_dev != generations_stat.st_dev:
            raise GenerationValidationError(
                "staging and generation directories are on different filesystems"
            )

        for name in REQUIRED_FILES:
            _write_file_sync(staging / name, payloads[name])

        manifest: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "generation_id": generation_id,
            "generation_name": generation_name,
            "parent_generation_id": parent_generation_id,
            "created_at": _utc_now(),
            "files": {
                name: {
                    "sha256": sha256_bytes(payloads[name]),
                    "size": len(payloads[name]),
                }
                for name in REQUIRED_FILES
            },
            "source": dict(source or {"kind": "manual"}),
            "change_summary": dict(change_summary or {}),
        }
        _write_file_sync(staging / MANIFEST_FILE, encode_json(manifest))

        # The COMMITTED marker is deliberately written only after this
        # validation succeeds. Staging directories have temporary names, so
        # validation is told which final generation name they represent.
        _validate_generation_dir(
            staging,
            expected_generation_id=generation_id,
            expected_generation_name=generation_name,
            require_marker=False,
        )

        marker = {
            "generation_id": generation_id,
            "generation_name": generation_name,
            "committed_at": _utc_now(),
        }
        _write_file_sync(staging / COMMITTED_MARKER, encode_json(marker))
        _validate_generation_dir(
            staging,
            expected_generation_id=generation_id,
            expected_generation_name=generation_name,
            require_marker=True,
        )

        _fsync_directory(staging)
        _fsync_directory(generations_dir)
        _fsync_directory(root)

        # Windows cannot replace a non-empty directory. The writer lock and
        # generation ID check above guarantee that destination does not exist.
        os.replace(str(staging), str(destination))

        _fsync_directory(generations_dir)
        _fsync_directory(root)

        try:
            return _snapshot_from_dir(destination)
        except GenerationValidationError:
            _quarantine_generation(root, destination)
            raise
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def _quarantine_generation(root: Path, generation_dir: Path) -> None:
    quarantine_root = root / QUARANTINE_DIR_NAME
    quarantine_root.mkdir(parents=True, exist_ok=True)
    suffix = str(int(time.time() * 1000))
    target = quarantine_root / f"{generation_dir.name}-invalid-{suffix}"
    counter = 1
    while target.exists():
        target = quarantine_root / f"{generation_dir.name}-invalid-{suffix}-{counter}"
        counter += 1
    os.replace(str(generation_dir), str(target))


def _snapshot_from_dir(path: Path) -> GenerationSnapshot:
    _validate_generation_dir(path, require_marker=True)
    manifest = _parse_json_bytes((path / MANIFEST_FILE).read_bytes())
    files: dict[str, FileRecord] = {}
    for name in REQUIRED_FILES:
        record = manifest["files"][name]
        files[name] = FileRecord(
            sha256=record["sha256"],
            size=record["size"],
        )
    return GenerationSnapshot(
        path=path,
        generation_id=manifest["generation_id"],
        manifest=manifest,
        files=files,
    )


def _validate_generation_dir(
    path: Path,
    *,
    expected_generation_id: int | None = None,
    expected_generation_name: str | None = None,
    require_marker: bool,
) -> None:
    if not path.is_dir() or path.is_symlink():
        raise GenerationValidationError(f"not a generation directory: {path}")

    if expected_generation_name is None:
        path_generation_id = _generation_id_from_name(path.name)
        if path_generation_id is None:
            raise GenerationValidationError(
                f"invalid generation directory name: {path.name}"
            )
        if (
            expected_generation_id is not None
            and path_generation_id != expected_generation_id
        ):
            raise GenerationValidationError(
                f"generation directory {path.name} does not match expected ID "
                f"{expected_generation_id}"
            )
    elif _generation_id_from_name(expected_generation_name) is None:
        raise GenerationValidationError(
            f"invalid expected generation name: {expected_generation_name}"
        )

    manifest_path = path / MANIFEST_FILE
    if not manifest_path.is_file():
        raise GenerationValidationError(f"missing manifest: {manifest_path}")
    try:
        manifest = _parse_json_bytes(manifest_path.read_bytes())
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise GenerationValidationError(f"invalid manifest: {exc}") from exc

    effective_name = expected_generation_name or path.name
    _validate_manifest(manifest, effective_name, expected_generation_id)
    generation_id = manifest["generation_id"]

    allowed = set(REQUIRED_FILES) | {MANIFEST_FILE}
    if require_marker:
        allowed.add(COMMITTED_MARKER)
        marker_path = path / COMMITTED_MARKER
        if not marker_path.is_file():
            raise GenerationValidationError(f"missing COMMITTED marker: {marker_path}")
        try:
            marker = _parse_json_bytes(marker_path.read_bytes())
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise GenerationValidationError(f"invalid COMMITTED marker: {exc}") from exc
        if not isinstance(marker, dict):
            raise GenerationValidationError("COMMITTED marker must be a JSON object")
        if marker.get("generation_id") != generation_id:
            raise GenerationValidationError("COMMITTED marker generation ID mismatch")
        if marker.get("generation_name") != effective_name:
            raise GenerationValidationError("COMMITTED marker generation name mismatch")

    for child in path.iterdir():
        if child.name not in allowed:
            raise GenerationValidationError(
                f"unexpected file in generation {path.name}: {child.name}"
            )

    for name in REQUIRED_FILES:
        file_path = path / name
        if not file_path.is_file() or file_path.is_symlink():
            raise GenerationValidationError(f"missing or unsafe generation file: {name}")
        try:
            payload = file_path.read_bytes()
        except OSError as exc:
            raise GenerationValidationError(f"cannot read generation file {name}: {exc}") from exc
        record = manifest["files"][name]
        if len(payload) != record["size"]:
            raise GenerationValidationError(f"size mismatch for {name}")
        if sha256_bytes(payload).lower() != record["sha256"].lower():
            raise GenerationValidationError(f"hash mismatch for {name}")


def _validate_manifest(
    manifest: Any, generation_name: str, expected_generation_id: int | None
) -> None:
    if not isinstance(manifest, dict):
        raise GenerationValidationError("manifest must be a JSON object")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise GenerationValidationError("unsupported manifest schema version")
    if manifest.get("generation_name") != generation_name:
        raise GenerationValidationError("manifest generation name mismatch")

    generation_id = manifest.get("generation_id")
    if not isinstance(generation_id, int) or generation_id < 1:
        raise GenerationValidationError("manifest generation ID must be a positive integer")
    if _generation_name(generation_id) != generation_name:
        raise GenerationValidationError("manifest generation ID and name disagree")
    if expected_generation_id is not None and generation_id != expected_generation_id:
        raise GenerationValidationError("manifest generation ID mismatch")

    parent = manifest.get("parent_generation_id")
    if parent is not None:
        if not isinstance(parent, int) or parent < 1 or parent >= generation_id:
            raise GenerationValidationError("invalid parent generation ID")

    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(REQUIRED_FILES):
        raise GenerationValidationError("manifest file list is incomplete or unexpected")
    for name in REQUIRED_FILES:
        record = files[name]
        if not isinstance(record, dict):
            raise GenerationValidationError(f"manifest record for {name} must be an object")
        sha = record.get("sha256")
        size = record.get("size")
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise GenerationValidationError(f"invalid SHA-256 for {name}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise GenerationValidationError(f"invalid size for {name}")

    if not isinstance(manifest.get("source"), dict):
        raise GenerationValidationError("manifest source must be an object")
    if not isinstance(manifest.get("change_summary"), dict):
        raise GenerationValidationError("manifest change_summary must be an object")
