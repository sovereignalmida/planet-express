"""Building typed scans in tests (4.6: every consumer takes a MonitorSnapshot, docs/designs/v4.6-typed-consumers.md).

Tests keep writing the sections they care about as the dicts Leela saves; `as_scan` turns them into the scan the consumers
read, filling only the top-level keys a fixture usually leaves out. A fixture in a shape Leela never writes fails validation
here, and is fixed to Leela's shape rather than loosened."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

from pydantic import BaseModel

from planet_express.core.state_models import MonitorSnapshot


def as_scan(sections=None, **more) -> MonitorSnapshot:
    """A MonitorSnapshot from a dict of sections (or keywords). A MonitorSnapshot is returned as it is."""
    if isinstance(sections, MonitorSnapshot) and not more:
        return sections
    data = {"timestamp": "2026-12-09T10:00:00+00:00", "agent": "casa_leela", "mode": "full", **(sections or {}), **more}
    return MonitorSnapshot.model_validate(data)


def saved(value):
    """A typed row, or a list or dict of them, in its saved form: what casa_leela.as_saved did before 4.6."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [saved(item) for item in value]
    if isinstance(value, dict):
        return {key: saved(item) for key, item in value.items()}
    return value


def without_pre_5_cert_names(scan):
    """A saved scan as 5.0 saves it: a cert row's days_remaining/status (the pre-1r names Leela wrote beside days_left/tier
    until 5.0) read as the new names when those are missing, then dropped (state_models.CertRow)."""
    out = dict(scan)
    rows = []
    for row in out.get("certs") or []:
        if isinstance(row, dict) and ("days_remaining" in row or "status" in row):
            row = dict(row)
            for new, old in (("days_left", "days_remaining"), ("tier", "status")):
                if old in row:
                    row.setdefault(new, row.pop(old))
        rows.append(row)
    if "certs" in out:
        out["certs"] = rows
    return out
