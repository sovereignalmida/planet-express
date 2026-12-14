"""4.13.1: a change on another host whose outcome PE could not read back goes on NEEDS YOU (multi-host level 3 §8), and the
operator can mark it checked. PE never guesses the outcome: marking it checked only takes it off the list (and closes a
rollback window held for it)."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.core.store import INDEFINITE_EXPIRY, Store
from planet_express.integrations import rpc
from planet_express.integrations.rpc import RpcError, build_core_handlers


def _store(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    return store


def _step(store, *, step_type="update.canary", host="casalab", effect="unknown", status="failed", window=False):
    approval, _ = store.propose(action="docker.restart_service", target_key="@casalab/pe-canary-test/canary",
                                target={"stack": "pe-canary-test", "service": "canary", "container": "c"},
                                risk="R3", requested_via="dashboard", requested_by="t")
    execution = store.approve_and_create_execution(approval["id"], decided_by="t", arrived_at=1)
    params = {"stack": "pe-canary-test", "service": "canary", **({"host": host} if host else {})}
    store.create_steps(execution["id"], [{"type": step_type, "params": params, "binding": {}}])
    if window:
        store.open_rollback_candidate(execution["id"], 1, stack="pe-canary-test", service="canary",
                                      image_reference="alpine:latest", old_image_id="a" * 64,
                                      expires_at=INDEFINITE_EXPIRY, host=host,
                                      hold_tag="pe-hold/pe-canary-test-canary:" + execution["id"][:8])
    store.mark_step_dispatched(execution["id"], 1)
    store.finish_step(execution["id"], 1, status=status, effect=effect, reason="the old image is gone from casalab")
    return execution["id"]


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(rpc, "NEEDS_TTL_S", -1.0)


def test_an_unknown_remote_step_is_listed_until_marked_checked(tmp_path, fresh):
    store = _store(tmp_path)
    execution_id = _step(store)
    _step(store, effect="applied", status="passed")                  # settled: not listed
    _step(store, host=None)                                           # this host's own: not this list
    handlers = build_core_handlers(Mock(), store)
    [row] = handlers["execution.unknown_remote"]({})
    assert row["execution_id"] == execution_id and row["host"] == "casalab" and row["stack"] == "pe-canary-test"
    assert row["target"] == "canary" and row["checked"] is False and row["window_held"] is False
    assert "old image is gone" in row["reason"]
    assert handlers["needs.list"]({})["unknown_steps"] == 1

    params = {"execution_id": execution_id, "step_n": 1, "operator": "alice"}
    assert handlers["execution.acknowledge_unknown"](params)["outcome"] == "acknowledged"
    assert handlers["execution.unknown_remote"]({}) == []
    assert handlers["needs.list"]({})["unknown_steps"] == 0
    assert handlers["execution.acknowledge_unknown"](params)["outcome"] == "refused"     # once
    [step] = store.list_steps(execution_id)
    assert step["effect"] == "unknown"                                # never guessed
    assert step["pre_state"]["acknowledged_by"] == "alice"
    with store._connect() as conn:
        [event] = conn.execute("SELECT payload FROM events WHERE kind='execution.unknown_acknowledged'").fetchall()
    assert '"operator": "alice"' in event[0]


def test_a_checked_read_says_only_a_person_can_tell(tmp_path):
    store = _store(tmp_path)
    execution_id = _step(store)
    store.settle_unknown_step(execution_id, 1, effect=None, reason="it runs the new image, which PE never watched")
    [row] = build_core_handlers(Mock(), store)["execution.unknown_remote"]({})
    assert row["checked"] is True and row["checked_at"]


def test_checked_closes_the_held_window_and_settling_the_window_marks_the_step(tmp_path, fresh):
    store = _store(tmp_path)
    handlers = build_core_handlers(Mock(), store)
    first = _step(store, window=True)
    [row] = handlers["execution.unknown_remote"]({})
    assert row["window_held"] is True
    assert handlers["needs.list"]({})["count"] == 1                   # one decision, counted once
    done = handlers["execution.acknowledge_unknown"]({"execution_id": first, "step_n": 1, "operator": "alice"})
    assert "window is closed" in done["message"]
    assert handlers["canary.candidates"]({}) == []

    second = _step(store, window=True)
    assert handlers["canary.settle"]({"execution_id": second, "step_n": 1, "operator": "alice"})["outcome"] == "settled"
    assert handlers["execution.unknown_remote"]({}) == []
    assert handlers["needs.list"]({})["count"] == 0


@pytest.mark.parametrize("bad", [
    {"execution_id": "zz", "step_n": 1, "operator": "alice"},
    {"execution_id": "a" * 12, "step_n": -1, "operator": "alice"},
    {"execution_id": "a" * 12, "step_n": 1},
    {"execution_id": "a" * 12, "step_n": 1, "operator": "alice", "effect": "applied"},
])
def test_acknowledge_rejects_malformed_params(tmp_path, bad):
    with pytest.raises(RpcError):
        build_core_handlers(Mock(), _store(tmp_path))["execution.acknowledge_unknown"](bad)


def test_checked_history_never_pushes_an_open_step_off_the_list(tmp_path):
    """Codex, 4.13.1: checked steps stay `unknown`, so they must not count toward the list's limit."""
    store = _store(tmp_path)
    oldest = _step(store)
    for _ in range(4):
        newer = _step(store)
        store.acknowledge_unknown_step(newer, 1, "alice")
    assert [s["execution_id"] for s in store.open_unknown_remote_steps(limit=2)] == [oldest]


def test_the_count_is_never_capped_by_the_list(tmp_path, fresh):
    store = _store(tmp_path)
    for _ in range(3):
        _step(store)
    monkeypatch_limit = store.open_unknown_remote_steps
    store.open_unknown_remote_steps = lambda limit=50: monkeypatch_limit(limit=1)
    assert build_core_handlers(Mock(), store)["needs.list"]({})["unknown_steps"] == 3
