"""Writes tests/data/v4_6_parity/golden.json: every in-memory consumer's output on the fixed scans, computed by the code as it
stood before 4.6 changed the consumers (Leela's dict in). Run once, from the repo root, before any consumer changes:

    CASA_CONFIG=$PWD/config.example.yaml venv/bin/python tests/v4_6_capture_golden.py

Kept for the record of how the golden values were made. Re-running it after 4.6 would capture the new code against itself.
"""

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
os.environ.setdefault("CASA_CONFIG", str(HERE.parent / "config.example.yaml"))

from v4_6_scans import outputs, scans

from planet_express.core.state_models import MonitorSnapshot


def main() -> None:
    golden = {}
    for name, scan in scans().items():
        # What 4.5's Leela handed the consumers: each row flattened by model_dump (as_saved), so rows are in model field order
        # and dict sections (services, backups) keep their order. Checked equal to the fixture, so it is a scan Leela writes.
        leela_dict = MonitorSnapshot.model_validate(scan).model_dump(mode="json")
        assert leela_dict == scan, f"{name}: the fixture is not a scan Leela writes"
        golden[name] = {"scan": leela_dict, "outputs": outputs(json.loads(json.dumps(leela_dict)))}
    target = HERE / "data" / "v4_6_parity" / "golden.json"
    target.write_text(json.dumps(golden, indent=1) + "\n")       # key order kept: Hermes's JSON depends on it
    print(f"wrote {target} ({len(golden)} scans)")


if __name__ == "__main__":
    main()
