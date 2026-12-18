"""Offline smoke test for tools/update_embassy_data.py.

This validates a tiny local dump fixture in dry-run mode. It makes no network
calls and writes no state.
"""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def make_dump(path: Path) -> None:
    root = ET.Element("REGIONS", api_version="13")
    for name in ["Alpha", "Beta"]:
        region = ET.SubElement(root, "REGION")
        ET.SubElement(region, "NAME").text = name
    path.write_bytes(gzip.compress(ET.tostring(root, encoding="utf-8")))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        dump_path = Path(td) / "regions.xml.gz"
        make_dump(dump_path)
        cmd = [
            sys.executable,
            str(ROOT / "tools" / "update_embassy_data.py"),
            "--dry-run",
            "--dump-file",
            str(dump_path),
        ]
        subprocess.run(cmd, check=True, cwd=str(ROOT))

    data_file = ROOT / "embassy_data.json"
    with open(data_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        print("FAIL: embassy_data.json is not a JSON object")
        return 2
    print(f"Loaded embassy_data.json with {len(data)} regions; dry-run dump validation OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
