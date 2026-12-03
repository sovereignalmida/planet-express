"""state_models' typed scan rows (docs/designs/v4.4-scan-records.md): strict keys, and saved as the same JSON Leela always wrote."""

import json
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

from planet_express.core.incidents import scan_id
from state_models import ContainerRow, MonitorSnapshot, ServiceObservation, StackRow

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


def test_omitted_fields_all_exist():
    for model in (ContainerRow, ServiceObservation, StackRow):
        assert model._OMIT_WHEN_DEFAULT <= set(model.model_fields), model.__name__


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
