"""state_models' typed scan rows (docs/designs/v4.4-scan-records.md, v4.5-scan-sections.md): strict keys, and saved as the same
JSON Leela always wrote."""

import json
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

from planet_express.core import state_models
from planet_express.core.incidents import scan_id
from planet_express.core.state_models import (
    BackupJob,
    CertError,
    CertNote,
    CertRow,
    ContainerRow,
    DiskRow,
    DockerDisk,
    ImageCandidate,
    MonitorSnapshot,
    Mounts,
    NfsDiscoveryFailure,
    NfsProbe,
    OtherHost,
    ServiceObservation,
    StackRow,
    SystemInfo,
    UnraidExports,
    VpnPortForwarding,
)

# Each pair: the row built as Leela builds it, and the literal dict Leela wrote before the rows were typed.
CONTAINERS = [
    ({"name": "CASA_WEB", "id": "abc123def456", "status": "Up 2 days (healthy)", "image": "web:1", "health": "healthy",
          "restart_count": 0, "restarts_since_last_scan": 0},
     {"name": "CASA_WEB", "id": "abc123def456", "status": "Up 2 days (healthy)", "image": "web:1", "health": "healthy",
      "restart_count": 0, "restarts_since_last_scan": 0}),
    ({"name": "CASA_UNREAD", "id": "1", "status": "Up 1 hour", "image": "x", "health": "", "restart_count": 0,
          "restart_count_read": False, "restarts_since_last_scan": None},
     {"name": "CASA_UNREAD", "id": "1", "status": "Up 1 hour", "image": "x", "health": "", "restart_count": 0,
      "restart_count_read": False, "restarts_since_last_scan": None}),
    ({"name": "CASA_LOOP", "id": "2", "status": "Restarting (1) 3 seconds ago", "image": "x", "health": "", "restart_count": 40,
          "restarts_since_last_scan": 12, "crash_looping": True,
          "issue": "crash-looping (12 restarts since the last scan), not running (Restarting (1) 3 seconds ago)"},
     {"name": "CASA_LOOP", "id": "2", "status": "Restarting (1) 3 seconds ago", "image": "x", "health": "",
      "restart_count": 40, "restarts_since_last_scan": 12, "crash_looping": True,
      "issue": "crash-looping (12 restarts since the last scan), not running (Restarting (1) 3 seconds ago)"}),
    ({"name": "CASA_MIGRATE", "id": "3", "status": "Exited (0) 2 days ago", "image": "x", "health": "", "restart_count": 0,
          "restarts_since_last_scan": 0, "finished_one_shot": True},
     {"name": "CASA_MIGRATE", "id": "3", "status": "Exited (0) 2 days ago", "image": "x", "health": "", "restart_count": 0,
      "restarts_since_last_scan": 0, "finished_one_shot": True}),
]

STACKS = [
    ({"stack": "app", "status": "complete", "expected_count": 2, "present_count": 2, "missing_services": [],
          "services": {"web": {"status": "healthy", "state": "running(healthy)", "container": "CASA_WEB"},
                    "db": {"status": "healthy", "state": "exited(0), finished one-shot", "container": "CASA_DB"}}},
     {"stack": "app", "status": "complete", "expected_count": 2, "present_count": 2, "missing_services": [],
      "services": {"web": {"status": "healthy", "state": "running(healthy)", "container": "CASA_WEB"},
                   "db": {"status": "healthy", "state": "exited(0), finished one-shot", "container": "CASA_DB"}}}),
    ({"stack": "media", "status": "incomplete", "expected_count": 3, "present_count": 1, "missing_services": ["a", "b"],
          "services": {"a": {"status": "failing", "state": "absent"},
                    "b": {"status": "failing", "state": "exited(1)", "container": "CASA_B"},
                    "c": {"status": "unknown", "state": "running(starting), running", "container": None}},
          "alert": "HIGH"},
     {"stack": "media", "status": "incomplete", "expected_count": 3, "present_count": 1, "missing_services": ["a", "b"],
      "services": {"a": {"status": "failing", "state": "absent"},
                   "b": {"status": "failing", "state": "exited(1)", "container": "CASA_B"},
                   "c": {"status": "unknown", "state": "running(starting), running"}},
      "alert": "HIGH"}),
    ({"stack": "broken", "status": "unknown", "error": "Compose returned no services", "missing_services": [], "services": {},
          "alert": "MEDIUM"},
     {"stack": "broken", "status": "unknown", "error": "Compose returned no services", "missing_services": [],
      "services": {}, "alert": "MEDIUM"}),
]


@pytest.mark.parametrize("built, written", CONTAINERS, ids=lambda v: v.get("name", "") if isinstance(v, dict) else "")
def test_a_container_row_saves_the_json_leela_always_wrote(built, written):
    assert ContainerRow(**built).model_dump(mode="json") == written
    assert ContainerRow.model_validate(written).model_dump(mode="json") == written      # and reads back to itself


@pytest.mark.parametrize("built, written", STACKS, ids=lambda v: v.get("stack", "") if isinstance(v, dict) else "")
def test_a_stack_row_saves_the_json_leela_always_wrote(built, written):
    assert StackRow(**built).model_dump(mode="json") == written
    assert StackRow.model_validate(written).model_dump(mode="json") == written


def test_container_and_readable_stack_keys_keep_leelas_order():
    """Byte-for-byte for these two: the fields are declared in the order Leela wrote its keys."""
    for built, written in CONTAINERS + STACKS[:2]:
        row = (ContainerRow if "name" in built else StackRow)(**built)
        assert list(json.loads(row.model_dump_json())) == list(written)


def test_only_a_default_value_is_left_out_never_a_merely_falsy_one():
    row = ContainerRow(name="x", restart_count=0, issue="")
    dumped = row.model_dump(mode="json")
    assert dumped["restart_count"] == 0 and dumped["issue"] == "" and "restart_count_read" not in dumped
    assert ContainerRow(name="x", restart_count_read=False).model_dump()["restart_count_read"] is False


ALL_ROW_MODELS = [m for m in vars(state_models).values()
                  if isinstance(m, type) and issubclass(m, state_models._Row) and m is not state_models._Row]


def test_omitted_fields_all_exist():
    assert len(ALL_ROW_MODELS) >= 19
    for model in ALL_ROW_MODELS:
        assert model._OMIT_WHEN_DEFAULT <= set(model.model_fields), model.__name__
        assert model._OMIT_WHEN_UNSET <= set(model.model_fields), model.__name__


def test_the_scan_id_survives_a_save_and_a_read():
    snapshot = MonitorSnapshot(timestamp="2026-12-02T10:00:00+00:00",
                               containers=[ContainerRow(**c) for c, _ in CONTAINERS],
                               stack_completeness=[StackRow(**s) for s, _ in STACKS])
    before = scan_id(snapshot.model_dump(mode="json"))
    reread = MonitorSnapshot.model_validate_json(snapshot.model_dump_json())
    assert scan_id(reread.model_dump(mode="json")) == before
    # and it is the ID of the dicts Leela wrote before typing, so no scan's ID moved with 4.4
    legacy = {**snapshot.model_dump(mode="json"), "containers": [w for _, w in CONTAINERS],
              "stack_completeness": [w for _, w in STACKS]}
    assert scan_id(legacy) == before


def test_farnsworths_dict_snapshot_validates_into_typed_rows():
    """Farnsworth saves MonitorSnapshot(**snapshot) from run_full's dicts."""
    m = MonitorSnapshot(timestamp="t", containers=[w for _, w in CONTAINERS], stack_completeness=[w for _, w in STACKS])
    assert isinstance(m.containers[0], ContainerRow) and isinstance(m.stack_completeness[1].services["b"], ServiceObservation)
    assert m.containers[3].finished_one_shot and m.containers[0].up and not m.containers[3].up


@pytest.mark.parametrize("bad", [
    {"name": "x", "finished_oneshot": True},            # a misspelt key
    {"name": "x", "health": "sick"},
    {"id": "no-name"},
])
def test_a_bad_container_row_fails_where_it_is_built(bad):
    with pytest.raises(ValidationError):
        ContainerRow(**bad)


@pytest.mark.parametrize("bad", [
    {"stack": "s", "alerts": "HIGH"},
    {"stack": "s", "alert": "SEVERE"},
    {"stack": "s", "status": "partial"},
    {"stack": "s", "services": {"a": {"status": "broken", "state": "x"}}},
    {"stack": "s", "services": {"a": {"status": "healthy", "state": "x", "contaner": "c"}}},
])
def test_a_bad_stack_row_fails_where_it_is_built(bad):
    with pytest.raises(ValidationError):
        StackRow(**bad)


def test_rows_are_frozen():
    with pytest.raises(ValidationError):
        ContainerRow(name="x").issue = "y"


def test_a_partial_old_row_still_loads_with_the_defaults_consumers_used():
    """Fixtures and old files wrote partial rows; the consumers' .get() defaults are the model's defaults."""
    c = ContainerRow.model_validate({"name": "x", "status": "Exited (1) 1 hour ago"})
    assert (c.id, c.image, c.health, c.restart_count, c.issue, c.crash_looping, c.up) == ("", "", "", 0, None, False, False)
    s = StackRow.model_validate({"stack": "y", "status": "complete"})
    assert (s.services, s.alert, s.missing_services, s.expected_count) == ({}, None, [], None)


def test_a_stack_row_must_say_its_status():
    """No default is honest: "unknown" would turn a row consumers read as fine into "unreadable"."""
    with pytest.raises(ValidationError):
        StackRow.model_validate({"stack": "y"})


def test_the_design_preview_fixture_is_a_valid_scan(tmp_path):
    """scripts/design_preview.py writes a fake scan the dashboard must load, or the preview shows no containers at all."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import design_preview
    design_preview.write_fixtures(tmp_path)
    m = MonitorSnapshot.model_validate_json((tmp_path / "latest_monitor.json").read_text())
    assert m.containers and m.stack_completeness
    assert any(c.crash_looping for c in m.containers) and any(c.issue == "healthcheck failing" for c in m.containers)


# ── 4.5: the other sections. Each entry is a literal dict Leela writes on one of its paths (docs/designs/v4.5-scan-sections.md).
SECTIONS = [
    (DiskRow, {"mount": "/", "source": "/dev/sdb2", "used_pct": 54}),
    (DiskRow, {"mount": "/mnt/media", "source": "//nas/media", "used_pct": 93, "alert": "CRITICAL"}),
    (DockerDisk, {"rows": [{"type": "Images", "total_count": "40", "active": "35", "size": "20.1GB",
                            "reclaimable": "3.2GB (15%)"}]}),
    (DockerDisk, {"rows": []}),
    (Mounts, {"active_count": 4, "missing": ["/mnt/casabu"], "unarmed_automounts": ["mnt-casabu.automount"]}),
    (UnraidExports, {"reachable": True, "duplicate_fsids": ["fsid=3"], "alert": "HIGH"}),
    (UnraidExports, {"reachable": True, "duplicate_fsids": []}),
    (UnraidExports, {"reachable": False, "error": "ssh: connect to host unraid port 22: No route to host",
                     "duplicate_fsids": []}),
    (NfsProbe, {"container": "CASA_IMMICH", "path": "/photos", "mount": "/mnt/photos", "nfs": "/mnt/photos",
                "status": "ok"}),
    (NfsProbe, {"container": "CASA_IMMICH", "path": "/photos", "mount": "/mnt/photos", "nfs": "/mnt/photos",
                "status": "stale", "error": "stat: Stale file handle", "alert": "HIGH"}),
    (NfsProbe, {"container": "CASA_APP", "path": "/data", "mount": "/mnt/d", "nfs": "/mnt", "status": "unavailable",
                "error": "exec: \"stat\": executable file not found in $PATH"}),
    (NfsProbe, {"container": "CASA_EXTRA", "path": "/extra", "mount": None, "nfs": None, "status": "ok"}),   # a watchlist row
    (NfsDiscoveryFailure, {"container": None, "path": None, "status": "unknown", "error": "findmnt discovery failed: boom",
                           "alert": "MEDIUM"}),
    (VpnPortForwarding, {"reachable": False, "error": "GSP_GTN_API_KEY not found in network/.env", "alert": "HIGH",
                         "issue": "cannot verify VPN port forwarding -- API key missing"}),
    (VpnPortForwarding, {"reachable": False, "error": "refused", "alert": "HIGH",
                         "issue": "cannot verify VPN port forwarding -- gluetun control server unreachable: refused"}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 47268, "qbit_port": 47268}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 0, "issue": "gluetun cleared its forwarded port 10 min ago",
                         "within_renewal_grace": True, "grace_evidence": "port lost", "grace_evidence_seconds": 600}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 2, "qbit_port": 1, "issue": "qBittorrent is on 1",
                         "within_renewal_grace": True, "grace_evidence": "port obtained", "grace_evidence_seconds": 30}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 0, "alert": "HIGH", "issue": "no forwarded port for over 2h"}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 2, "qbit_port": 1, "alert": "HIGH", "issue": "GSP sync is stuck"}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 0, "issue": "the fault cleared while this check was running",
                         "within_renewal_grace": True, "grace_evidence": "recovered during the check",
                         "grace_evidence_seconds": 0}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 5, "alert": "HIGH", "issue": "could not read qBittorrent's config: x"}),
    (VpnPortForwarding, {"reachable": True, "gluetun_port": 5, "alert": "HIGH",
                         "issue": "could not find Session\\Port in qBittorrent's config"}),
    (SystemInfo, {"memory_summary": "Mem: 15Gi 9.4Gi", "uptime": " 10:00:00 up 3 days", "recent_errors": ["a", "b"],
                  "recent_error_count": 2}),
    (SystemInfo, {"memory_summary": "", "uptime": "", "recent_errors": [], "recent_error_count": 0}),   # every read failed
    (BackupJob, {"state": "inactive", "result": "success", "exit_code": "0", "last_run": "Sun 2026-11-29 02:49:09 WET",
                 "next_run": "Sun 2026-12-06 02:30:00 WET", "last_trigger": "Sun 2026-11-29 02:30:00 WET", "cadence_hours": 168}),
    (BackupJob, {"state": "inactive", "result": "success", "exit_code": "0", "last_run": "n/a", "last_trigger": "n/a"}),
    (ImageCandidate, {"repo": "jellyfin/jellyfin", "tag": "latest", "created": "2 months ago", "id": "abc", "stale_days": 60}),
    (CertRow, {"domain": "*.example.com", "sans": ["*.example.com", "example.com"], "resolver": "internal",
               "issuer": "Example CA", "expires": "Mar 21 12:00:00 2028 GMT", "days_left": 542, "tier": "valid",
               "life_pct": 100}),
    (CertRow, {"domain": "x.example.com", "sans": [], "resolver": "x", "issuer": "?", "expires": "?", "days_left": None,
               "tier": "valid", "life_pct": 0}),
    (CertError, {"error": "x.crt: declared in Traefik's dynamic config but missing on disk", "resolver": "x", "kind": "error"}),
    (CertError, {"error": "a pre-redesign error row"}),
    (CertNote, {"note": "No TLS certificates declared in Traefik's file provider (~/apps/network/proxy/dynamic/*.yml)."}),
    (OtherHost, {"host": "NAS", "ssh": "nas", "link": "https://nas.example", "reading": True, "reason": None, "total": 3,
                 "names": ["a", "b", "c"], "starting": [],
                 "problems": [{"name": "b", "image": "img", "state": "exited", "health": "", "restart_count": 0,
                               "issue": "not running (exited)", "crash_looping": False}]}),
    (OtherHost, {"host": "MINI", "ssh": "mini", "link": None, "reading": False, "reason": "no fresh reading", "total": None,
                 "names": [], "starting": [], "problems": []}),
]


@pytest.mark.parametrize("model, written", SECTIONS, ids=lambda v: v.__name__ if isinstance(v, type) else "")
def test_a_section_saves_the_json_leela_always_wrote_in_its_order(model, written):
    row = model.model_validate(written)
    assert row.model_dump(mode="json") == written
    assert list(json.loads(row.model_dump_json())) == list(written)


def _full_snapshot():
    by = lambda model: [w for m, w in SECTIONS if m is model]
    return {
        "schema_version": 1, "timestamp": "2026-12-03T10:00:00+00:00", "agent": "casa_leela", "mode": "full",
        "containers": [w for _, w in CONTAINERS], "stack_completeness": [w for _, w in STACKS],
        "disk": by(DiskRow), "docker_disk": by(DockerDisk)[0], "mounts": by(Mounts)[0], "unraid_exports": by(UnraidExports)[0],
        "nfs_mount_health": by(NfsProbe), "vpn_port_forwarding": by(VpnPortForwarding)[3], "system": by(SystemInfo)[0],
        "backups": {"weekly": by(BackupJob)[0], "daily": by(BackupJob)[1]}, "services": {"casa-stacks": "active"},
        "image_candidates": by(ImageCandidate), "certs": by(CertRow) + by(CertError), "other_hosts": by(OtherHost),
    }


def test_a_full_scan_keeps_its_json_and_its_scan_id():
    legacy = _full_snapshot()
    m = MonitorSnapshot.model_validate(legacy)
    assert m.model_dump(mode="json") == legacy and scan_id(m.model_dump(mode="json")) == scan_id(legacy)
    reread = MonitorSnapshot.model_validate_json(m.model_dump_json())
    assert scan_id(reread.model_dump(mode="json")) == scan_id(legacy)
    assert list(json.loads(m.model_dump_json())) == list(legacy)


@pytest.mark.parametrize("mode, sections", [
    ("status", {"containers": [w for _, w in CONTAINERS], "disk": [{"mount": "/", "source": "/dev/sdb2", "used_pct": 54}],
                "services": {"casa-stacks": "active"}}),
    ("updates", {"image_candidates": [{"repo": "r", "tag": "latest", "created": "5 weeks ago", "id": "i", "stale_days": 35}]}),
])
def test_a_partial_scan_saves_empty_sections_as_it_always_did(mode, sections):
    """Farnsworth saves status and updates scans too; an uncollected object section was {} on disk and still is."""
    m = MonitorSnapshot(timestamp="t", agent="casa_leela", mode=mode, **sections)
    saved = json.loads(m.model_dump_json())
    for name in ("docker_disk", "mounts", "unraid_exports", "vpn_port_forwarding", "system"):
        assert saved[name] == {} and getattr(m, name) is None
    for name in ("backups", "services"):
        assert saved[name] == sections.get(name, {})
    assert MonitorSnapshot.model_validate(saved).model_dump(mode="json") == saved


def test_a_typed_section_is_not_mistaken_for_an_empty_one():
    m = MonitorSnapshot(timestamp="t", mounts={"active_count": 0, "missing": [], "unarmed_automounts": []})
    assert m.mounts == Mounts() and json.loads(m.model_dump_json())["mounts"] == {
        "active_count": 0, "missing": [], "unarmed_automounts": []}


@pytest.mark.parametrize("written, kind", [
    ({"domain": "d", "tier": "valid"}, CertRow),
    ({"error": "e", "resolver": "r", "kind": "error"}, CertError),
    ({"error": "e"}, CertError),
    ({"note": "n"}, CertNote),
])
def test_each_cert_row_is_exactly_one_kind(written, kind):
    matches = []
    for model in (CertRow, CertError, CertNote):
        try:
            model.model_validate(written)
            matches.append(model)
        except ValidationError:
            pass
    assert matches == [kind]
    assert type(MonitorSnapshot(timestamp="t", certs=[written]).certs[0]) is kind


@pytest.mark.parametrize("field, bad", [
    ("disk", [{"mount": "/", "used_pct": 50, "alret": "HIGH"}]),
    ("disk", [{"mount": "/", "used_pct": 50, "alert": "SEVERE"}]),
    ("disk", [{"mount": "/", "used_pct": "50%"}]),
    ("docker_disk", {"rows": [{"type": "Images", "size": "1GB", "sise": "x"}]}),
    ("mounts", {"active_count": 1, "mising": []}),
    ("unraid_exports", {"reachable": True, "duplicate_fsid": []}),
    ("nfs_mount_health", [{"container": "c", "path": "/p", "status": "fine"}]),
    ("nfs_mount_health", [{"container": "c", "path": "/p", "status": "ok", "alert": "LOW"}]),
    ("nfs_mount_health", [{"container": None, "path": None, "status": "unknown", "error": "x"}]),   # no alert
    ("vpn_port_forwarding", {"reachable": True, "gluetun_prot": 5}),
    ("system", {"memory_summary": "m", "uptime": "u", "recent_errors": [], "recent_error_count": 0, "hostname": "h"}),
    ("backups", {"weekly": {"state": "inactive", "reslt": "success"}}),
    ("services", {"casa-stacks": "running"}),
    ("image_candidates", [{"repo": "r", "tag": "latest", "stale_day": 35}]),
    ("certs", [{"domain": "d", "tier": "soon"}]),
    ("certs", [{"domain": "d", "error": "e"}]),                                                     # two kinds at once
    ("other_hosts", [{"host": "h", "ssh": "s", "reading": True, "problms": []}]),
    ("other_hosts", [{"host": "h", "ssh": "s", "reading": True, "problems": [{"name": "c", "isue": "x"}]}]),
])
def test_a_bad_section_fails_where_it_is_built(field, bad):
    with pytest.raises(ValidationError):
        MonitorSnapshot(timestamp="t", **{field: bad})


def test_the_new_sections_load_their_old_partial_shapes():
    """Fixtures and older files wrote partial sections; every field a consumer read with a .get() default has that default."""
    m = MonitorSnapshot(timestamp="t", system={"uptime": "x"}, mounts={"active_count": 5, "missing": []},
                        backups={"weekly": {"result": "success"}}, image_candidates=[{"repo": "r", "tag": "latest", "stale_days": 35}],
                        disk=[{"mount": "/", "used_pct": 40}])
    assert m.system.recent_error_count == 0 and m.mounts.unarmed_automounts == [] and m.disk[0].alert is None
    job = m.backups["weekly"].model_dump(mode="json")
    assert "next_run" not in job and "cadence_hours" not in job          # an unset field is still saved as absent


def test_a_cert_saved_before_5_0_reads_and_saves_with_the_new_names_only():
    """Until 5.0 Leela wrote days_remaining/status beside days_left/tier. Such a row (a saved scan, a mission checkpoint)
    still reads, and is saved without the old names."""
    both = {"domain": "d", "resolver": "r", "days_left": 9, "tier": "renew_soon", "life_pct": 2, "days_remaining": 9,
            "status": "renew_soon"}
    assert CertRow.model_validate(both).model_dump(mode="json") == {"domain": "d", "resolver": "r", "days_left": 9,
                                                                    "tier": "renew_soon", "life_pct": 2}


def test_a_pre_1r_cert_with_only_the_old_names_keeps_its_expiry():
    """Codex review, 4.5: a pre-1r row has only days_remaining/status; its expiry must not be lost."""
    old = CertRow.model_validate({"domain": "d", "days_remaining": 3, "status": "expiring"}).model_dump(mode="json")
    assert old == {"domain": "d", "days_left": 3, "tier": "expiring"}


def test_the_new_name_wins_when_a_row_has_both_and_they_differ():
    row = CertRow.model_validate({"domain": "d", "days_left": 9, "days_remaining": 3, "tier": "valid", "status": "expired"})
    assert (row.days_left, row.tier) == (9, "valid")


def test_an_old_cert_gains_no_keys_that_would_hide_the_templates_fallbacks():
    """/code-review, 4.5: life_pct 0 and resolver "" added on dump hid c.get('life_pct', <from days_left>) and
    c.get('resolver', '?')."""
    old = {"domain": "d", "sans": ["d"], "issuer": "CA", "expires": "Jan 1 00:00:00 2030 GMT", "days_remaining": 200,
           "status": "valid"}
    dumped = CertRow.model_validate(old).model_dump(mode="json")
    assert "life_pct" not in dumped and "resolver" not in dumped
    assert dumped == {"domain": "d", "sans": ["d"], "issuer": "CA", "expires": "Jan 1 00:00:00 2030 GMT", "days_left": 200,
                      "tier": "valid"}


def test_a_null_gluetun_port_is_saved_as_written():
    """/code-review, 4.5: gluetun answering {"port": null} was saved as "gluetun_port": null before typing, and still is."""
    written = {"reachable": True, "gluetun_port": None, "issue": "x", "within_renewal_grace": True,
               "grace_evidence": "port lost", "grace_evidence_seconds": 60}
    assert VpnPortForwarding.model_validate(written).model_dump(mode="json") == written
    assert VpnPortForwarding(reachable=True, gluetun_port=None).model_dump(mode="json") == {"reachable": True, "gluetun_port": None}
