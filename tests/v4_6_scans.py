"""The fixed scans 4.6's golden-parity test feeds to every in-memory consumer (docs/designs/v4.6-typed-consumers.md).

Each scan is a dict as Leela writes it, built from the literal rows of tests/test_scan_rows.py plus the variants each consumer
branches on. The scans are copied into tests/data/v4_6_parity/golden.json when it is captured, so a later edit here cannot
change what the golden outputs were computed from.
"""

import copy
import json

from test_scan_rows import CONTAINERS, SECTIONS, STACKS

from planet_express.core.state_models import (
    BackupJob,
    CertError,
    CertNote,
    CertRow,
    DiskRow,
    DockerDisk,
    ImageCandidate,
    Mounts,
    NfsDiscoveryFailure,
    NfsProbe,
    OtherHost,
    SystemInfo,
    UnraidExports,
    VpnPortForwarding,
)

TS = "2026-12-09T10:00:00+00:00"


def _by(model):
    return [copy.deepcopy(w) for m, w in SECTIONS if m is model]


def _empty(mode="full", **sections):
    base = {"schema_version": 1, "timestamp": TS, "agent": "casa_leela", "mode": mode, "containers": [],
            "stack_completeness": [], "disk": [], "docker_disk": {}, "mounts": {}, "unraid_exports": {}, "nfs_mount_health": [],
            "vpn_port_forwarding": {}, "system": {}, "backups": {}, "services": {}, "image_candidates": [], "certs": [],
            "other_hosts": []}
    return {**base, **sections}


def _rich():
    return _empty(
        containers=[copy.deepcopy(w) for _, w in CONTAINERS] + [
            {"name": "CASA_SICK", "id": "4", "status": "Up 3 hours (unhealthy)", "image": "ghcr.io/x/sick:2", "health": "unhealthy",
             "restart_count": 2, "restarts_since_last_scan": 0, "issue": "healthcheck failing"},
            {"name": "CASA_DEAD", "id": "5", "status": "Exited (137) 1 hour ago", "image": "postgres:16", "health": "",
             "restart_count": 0, "restarts_since_last_scan": 0, "issue": "not running (Exited (137) 1 hour ago)"},
            {"name": "CASA_WARM", "id": "6", "status": "Up 20 seconds (health: starting)", "image": "x", "health": "starting",
             "restart_count": 0, "restarts_since_last_scan": 0}],
        stack_completeness=[copy.deepcopy(w) for _, w in STACKS],
        disk=_by(DiskRow) + [{"mount": "/boot", "source": "/dev/sda1", "used_pct": 81, "alert": "HIGH"}],
        docker_disk=_by(DockerDisk)[0], mounts=_by(Mounts)[0], unraid_exports=_by(UnraidExports)[0],
        nfs_mount_health=_by(NfsProbe), vpn_port_forwarding=_by(VpnPortForwarding)[6], system=_by(SystemInfo)[0],
        backups={"weekly": _by(BackupJob)[0], "daily": _by(BackupJob)[1],
                 "offsite": {"state": "failed", "result": "exit-code", "exit_code": "1", "last_run": "Mon 2026-12-07 03:00:00 WET",
                             "last_trigger": "Mon 2026-12-07 03:00:00 WET"},
                 "never": {"state": "inactive", "result": "unknown", "exit_code": "?", "last_run": "n/a", "last_trigger": "n/a"}},
        services={"casa-stacks": "active", "casa-backup.timer": "inactive", "casa-odd": "unknown"},
        image_candidates=_by(ImageCandidate), certs=_by(CertRow) + _by(CertError), other_hosts=_by(OtherHost))


def _prunable(root_pct=92, reclaim="3.2GB (15%)", cache="1.5GB", containers=None, stacks=None):
    rows = [{"type": "Images", "total_count": "40", "active": "35", "size": "20.1GB", "reclaimable": reclaim},
            {"type": "Containers", "total_count": "30", "active": "29", "size": "1GB", "reclaimable": "10MB (1%)"},
            {"type": "Local Volumes", "total_count": "9", "active": "9", "size": "5GB", "reclaimable": "0B (0%)"},
            {"type": "Build Cache", "total_count": "120", "active": "0", "size": cache, "reclaimable": cache}]
    return _empty(
        containers=containers if containers is not None else [copy.deepcopy(CONTAINERS[0][1]), copy.deepcopy(CONTAINERS[3][1])],
        stack_completeness=stacks if stacks is not None else [copy.deepcopy(STACKS[0][1])],
        disk=[{"mount": "/", "source": "/dev/sdb2", "used_pct": root_pct}], docker_disk={"rows": rows})


def scans() -> dict[str, dict]:
    vpn = _by(VpnPortForwarding)
    unraid = _by(UnraidExports)
    out = {
        "rich": _rich(),
        "empty_full": _empty(),
        "status": _empty("status", containers=[copy.deepcopy(w) for _, w in CONTAINERS],
                         disk=[{"mount": "/", "source": "/dev/sdb2", "used_pct": 54},
                               {"mount": "/mnt/media", "source": "//nas/media", "used_pct": 93, "alert": "CRITICAL"}],
                         services={"casa-stacks": "active", "casa-backup.timer": "inactive"}),
        "status_clean": _empty("status", containers=[copy.deepcopy(CONTAINERS[0][1])],
                               disk=[{"mount": "/", "source": "/dev/sdb2", "used_pct": 54}], services={"casa-stacks": "active"}),
        "updates": _empty("updates", image_candidates=_by(ImageCandidate) + [
            {"repo": "ghcr.io/x/y", "tag": "latest", "created": "5 weeks ago", "id": "i2", "stale_days": 35}]),
        "updates_none": _empty("updates"),
        "vpn_unreachable_unraid_down": {**_rich(), "vpn_port_forwarding": vpn[1], "unraid_exports": unraid[2]},
        "vpn_clean_unraid_clean": {**_rich(), "vpn_port_forwarding": vpn[2], "unraid_exports": unraid[1],
                                   "nfs_mount_health": [_by(NfsDiscoveryFailure)[0]], "certs": _by(CertNote)},
        "vpn_grace": {**_rich(), "vpn_port_forwarding": vpn[3], "docker_disk": _by(DockerDisk)[1]},
        "two_cert_errors": {**_rich(), "certs": _by(CertError) + [
            {"error": "y.crt: unreadable (permission denied)", "resolver": "y", "kind": "error"}]},
        "system_empty": {**_rich(), "system": _by(SystemInfo)[1], "mounts": {"active_count": 2, "missing": [],
                                                                               "unarmed_automounts": []}},
        "prune_ok": _prunable(),
        "prune_small": _prunable(reclaim="200MB (1%)", cache="0B"),
        "prune_small_but_full": _prunable(root_pct=95, reclaim="200MB (1%)", cache="0B"),
        "prune_unreadable_size": _prunable(reclaim="lots"),
        "prune_root_fine": _prunable(root_pct=60),
        "prune_unsafe_container": _prunable(containers=[copy.deepcopy(CONTAINERS[0][1]), copy.deepcopy(CONTAINERS[2][1])]),
        "prune_unhealthy": _prunable(containers=[copy.deepcopy(_rich()["containers"][4])]),
        "prune_stack_unknown": _prunable(stacks=[copy.deepcopy(STACKS[2][1])]),
        "prune_stack_high": _prunable(stacks=[copy.deepcopy(STACKS[1][1])]),
        "prune_no_containers": _prunable(containers=[]),
        "prune_no_df": {**_prunable(), "docker_disk": {}},
    }
    return out


class _Notes:
    def __init__(self):
        self.texts = []

    def notify(self, text, *args, **kwargs):
        self.texts.append(text)


def outputs(scan) -> dict:
    """Every consumer's output for one scan, in JSON form. `scan` is whatever the consumers take: Leela's dict before 4.6, a
    MonitorSnapshot after. The calls are the same either way, so one function captures the golden values and checks them."""
    from pydantic import BaseModel

    from planet_express.agents import farnsworth, hermes
    from planet_express.core.incidents import observations_from_snapshot
    from planet_express.missions.verify.baseline import TooManyFindings, normalize

    def plain(value):
        return value.model_dump(mode="json") if isinstance(value, BaseModel) else value

    out = {
        "safe_to_prune": farnsworth._safe_to_prune(scan),
        "root_disk_alert": plain(farnsworth._docker_disk_alert(scan)),
        "prunable_bytes": farnsworth._prunable_bytes(scan),
        "has_incomplete_stacks": farnsworth._has_incomplete_stacks(scan),
        "hermes_json": json.dumps(hermes._slim_snapshot(scan), separators=(",", ":")),   # what analyze() sends
        "observations": [o.as_dict() for o in observations_from_snapshot(scan)],
    }
    for mode in ("status", "updates"):
        notes = _Notes()
        farnsworth._send_status_report(notes, scan, mode)
        out[f"report_{mode}"] = notes.texts
    notes = _Notes()
    farnsworth._report_other_hosts(notes, scan, quiet=False)
    out["other_hosts_report"] = notes.texts
    try:
        out["baseline"] = [f.model_dump(mode="json") for f in normalize(scan)]
    except TooManyFindings:
        out["baseline"] = "too many findings"
    return out
