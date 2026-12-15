"""Safe prune as a typed runbook (slice 5b-3, D38): the rollback-candidate gate now reads the
database and fails closed, where the old JSON file failed open."""

import os
import sys
from pathlib import Path

import pytest
from scan_helpers import as_scan

from planet_express.core.state_models import DiskRow

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.agents import farnsworth as fw
from planet_express.core.store import Store
from planet_express.integrations.notifier import FakeNotifier


class Commands:
    def __init__(self, store):
        self._store = store
        self.runs = []

    def run_automatic(self, runbook, *, origin, target_key, operator=None):
        from planet_express.application.command_service import AutomaticResult
        self.runs.append((origin, target_key))
        return AutomaticResult("passed", "freed 1.2GB", "e1", [])


class Unreadable:
    class _Store:
        def any_open_rollback_candidate(self, now):
            raise OSError("database is locked")

    def __init__(self):
        self._store = self._Store()
        self.runs = []

    def run_automatic(self, runbook, **_):
        raise AssertionError("a prune must not run while the window cannot be read")


@pytest.fixture(autouse=True)
def _fresh_alert_throttle(monkeypatch):
    monkeypatch.setattr(fw, "_blocked_prune_alerted", {"text": None, "at": 0.0})


@pytest.fixture
def state():
    s = fw.PipelineState()
    s.transition(fw.PipelineState.RUNNING)
    return s


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setattr(fw, "_docker_disk_alert", lambda snap: DiskRow(mount="/", used_pct=91, alert="HIGH"))
    monkeypatch.setattr(fw, "_has_incomplete_stacks", lambda snap: False)
    monkeypatch.setattr(fw, "_safe_to_prune", lambda snap: True)


def _store(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    return store


def _open_candidate(store, *, expires_at):
    approval, _ = store.propose(action="docker.restart_service", target_key="media/sonarr",
                                target={"stack": "media", "service": "sonarr", "container": "c"},
                                risk="R1", requested_via="telegram", requested_by="t")
    execution = store.approve_and_create_execution(approval["id"], decided_by="t", arrived_at=1)
    store.create_steps(execution["id"], [{"type": "update.canary",
                                          "params": {"stack": "media", "service": "sonarr"},
                                          "binding": {}}])
    store.open_rollback_candidate(execution["id"], 1, stack="media", service="sonarr",
                                  image_reference="nginx:1.27", old_image_id="a" * 64,
                                  expires_at=expires_at)
    return execution["id"]


def test_prune_runs_as_a_typed_runbook_when_nothing_is_in_flight(ready, state, tmp_path):
    commands = Commands(_store(tmp_path))
    notifier = FakeNotifier()
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert commands.runs == [("system", "prune:safe")]
    assert any("Safe prune ran" in m and "1.2GB" in m for m in notifier.notifications)


def test_an_open_rollback_window_stops_the_prune(ready, state, tmp_path):
    store = _store(tmp_path)
    _open_candidate(store, expires_at=time_far_future())
    commands = Commands(store)
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, commands)
    assert commands.runs == []


def test_a_held_window_blocks_the_prune_loudly_and_names_the_way_out(ready, state, tmp_path):
    # 2026-09-27 to 10-08, casaserver: a held window blocked every prune for eleven days and the
    # only trace was an info line while the disk sat at 84%.
    from planet_express.core.store import INDEFINITE_EXPIRY
    store = _store(tmp_path)
    execution_id = _open_candidate(store, expires_at=INDEFINITE_EXPIRY)
    commands, notifier = Commands(store), FakeNotifier()
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert commands.runs == []
    [message] = notifier.notifications
    assert "Safe prune is blocked" in message and "91%" in message
    assert "media/sonarr" in message and execution_id in message and "held" in message
    assert "SETTLE" in message


_PCT = {"v": 91}


def test_the_same_held_window_is_announced_once_a_day_not_every_scan(ready, state, tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(fw, "_docker_disk_alert",
                        lambda snap: DiskRow(mount="/", used_pct=_PCT["v"], alert="HIGH"))
    from planet_express.core.store import INDEFINITE_EXPIRY
    store = _store(tmp_path)
    _open_candidate(store, expires_at=INDEFINITE_EXPIRY)
    commands, notifier = Commands(store), FakeNotifier()
    for _ in range(3):
        fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert len(notifier.notifications) == 1
    monkeypatch.setitem(_PCT, "v", 95)   # disk drifts; still the same block, still one alert
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert len(notifier.notifications) == 1
    fw._blocked_prune_alerted["at"] -= fw.BLOCKED_PRUNE_REALERT_SECONDS + 1
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert len(notifier.notifications) == 2


def test_an_ordinary_grace_window_blocks_quietly(ready, state, tmp_path):
    store = _store(tmp_path)
    _open_candidate(store, expires_at=time_far_future())   # finite: closes by itself
    commands, notifier = Commands(store), FakeNotifier()
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert commands.runs == [] and notifier.notifications == []


def test_settling_a_held_window_lets_the_prune_run(ready, state, tmp_path):
    from planet_express.core.store import INDEFINITE_EXPIRY
    store = _store(tmp_path)
    execution_id = _open_candidate(store, expires_at=INDEFINITE_EXPIRY)
    assert store.settle_rollback_candidate(execution_id, 1, "alice")
    commands = Commands(store)
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, commands)
    assert commands.runs == [("system", "prune:safe")]


def test_an_unreadable_window_still_says_the_prune_is_blocked(ready, state):
    notifier = FakeNotifier()
    fw.maybe_run_safe_prune(as_scan(), notifier, state, Unreadable())
    [message] = notifier.notifications
    assert "Safe prune is blocked" in message and "could not be read" in message
    assert "SETTLE" not in message   # there is no window to point at


def test_an_expired_window_no_longer_stops_the_prune(ready, state, tmp_path):
    store = _store(tmp_path)
    _open_candidate(store, expires_at=1.0)
    commands = Commands(store)
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, commands)
    assert commands.runs == [("system", "prune:safe")]


def test_a_closed_window_no_longer_stops_the_prune(ready, state, tmp_path):
    store = _store(tmp_path)
    execution_id = _open_candidate(store, expires_at=time_far_future())
    assert store.close_rollback_candidate(execution_id, 1)
    commands = Commands(store)
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, commands)
    assert commands.runs == [("system", "prune:safe")]


def test_a_window_that_cannot_be_read_stops_the_prune(ready, state):
    # The old JSON gate caught its own errors and answered "nothing pending" — the wrong way for a
    # safety gate to fail.
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, Unreadable())


def test_no_command_service_means_no_prune(ready, state):
    fw.maybe_run_safe_prune(as_scan(), FakeNotifier(), state, None)


def time_far_future() -> float:
    import time
    return time.time() + 3600


class Failing(Commands):
    def run_automatic(self, runbook, *, origin, target_key, operator=None):
        from planet_express.application.command_service import AutomaticResult
        self.runs.append((origin, target_key))
        return AutomaticResult("failed", "images: failed (permission denied)", "e1", [])


def test_a_prune_that_did_not_complete_is_not_announced_as_success(ready, state, tmp_path):
    commands = Failing(_store(tmp_path))
    notifier = FakeNotifier()
    fw.maybe_run_safe_prune(as_scan(), notifier, state, commands)
    assert commands.runs == [("system", "prune:safe")]
    text = "\n".join(notifier.notifications)
    assert "did not complete" in text and "permission denied" in text
    assert "Safe prune ran automatically" not in text


# The bridge that honoured state/rollback_candidates.json through the 5b-3 upgrade went with the
# file itself in slice 5b-5: the window lives in the database now.
