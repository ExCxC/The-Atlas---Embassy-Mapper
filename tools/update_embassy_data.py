"""Updater for embassy_data.json (Phase 0 safe entry point).

This script no longer runs the legacy crawler. It uses the generation-backed
refresh engine and requires an explicit local dump file for dump reconciliation.
Live embassy API refresh is opt-in and requires a valid User-Agent.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from embassy_api.client import load_settings, NationStatesConfigError, NationStatesClient
from embassy_api.dump import load_dump_bytes
from embassy_state.generation import GenerationStore
from embassy_state.pipeline import run_region_refresh_queue
from embassy_state.refresh import RefreshManager

DATA_FILE = ROOT / "embassy_data.json"
BACKUP_DIR = ROOT / "tools" / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR = ROOT / "state"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("update_embassy_data")


def load_local_data() -> Dict[str, Any]:
    if not DATA_FILE.exists():
        return {}
    with DATA_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_backup():
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = BACKUP_DIR / f"embassy_data.{timestamp}.json"
    shutil.copy2(DATA_FILE, backup_path)
    logger.info("Wrote backup to %s", backup_path)
    return backup_path


def _read_dump_file(path: Path) -> bytes:
    payload = path.read_bytes()
    # Accept either raw .gz bytes or already-decompressed XML for local fixtures.
    if path.suffix.lower() in {".xml"}:
        return gzip.compress(payload)
    return payload


def main(
    *,
    dry_run: bool = False,
    dump_file: str | None = None,
    refresh_queue: bool = False,
    limit: int | None = None,
) -> int:
    local = load_local_data()
    logger.info("Loaded local data with %d regions", len(local))

    if dump_file is None:
        logger.info("No --dump-file provided. Legacy live crawl is disabled for safety.")
        logger.info("Nothing to do. Provide --dump-file to validate/reconcile a local dump.")
        return 0

    payload = _read_dump_file(Path(dump_file))
    dump = load_dump_bytes(payload, url=Path(dump_file).as_uri())
    logger.info("Validated local dump: %d regions (api_version=%s)", dump.region_count, dump.api_version)

    if dry_run:
        logger.info("Dry-run mode: dump validated, no state changes written")
        return 0

    store = GenerationStore(STATE_DIR)
    manager = RefreshManager(store)

    # Bootstrap from legacy files only if there is no committed generation yet.
    try:
        store.load_latest()
    except Exception:
        if DATA_FILE.exists():
            logger.info("Bootstrapping generation store from legacy data")
            store.bootstrap_from_legacy(DATA_FILE, DATA_FILE.with_suffix(".updated"))
        else:
            raise

    summary = manager.apply_dump_result(dump)
    logger.info("Dump reconciliation applied: %s", summary)

    if refresh_queue:
        settings = load_settings()
        if not settings.refresh_enabled:
            raise NationStatesConfigError(
                "Cannot --refresh-queue without a valid NATIONSTATES_USER_AGENT"
            )
        client = NationStatesClient(settings=settings)
        try:
            queue_result = run_region_refresh_queue(store=store, client=client, limit=limit)
        finally:
            client.close()
        logger.info("Queue processing result: %s", queue_result)

    # Optional explicit export for compatibility. Default is no overwrite.
    # (Caller can export manually after review.)
    logger.info("Refresh complete. Latest generation is committed under state/generations.")
    logger.info("Legacy embassy_data.json was not overwritten (export is intentionally opt-in)." )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="validate local dump but do not write state")
    parser.add_argument("--dump-file", help="path to local regions dump (.xml.gz or .xml)")
    parser.add_argument("--refresh-queue", action="store_true", help="process queued region API refresh jobs after dump reconciliation")
    parser.add_argument("--limit", type=int, default=None, help="max queued region jobs to process")
    args = parser.parse_args()
    try:
        raise SystemExit(
            main(
                dry_run=args.dry_run,
                dump_file=args.dump_file,
                refresh_queue=args.refresh_queue,
                limit=args.limit,
            )
        )
    except Exception as e:
        logger.error(str(e))
        raise
