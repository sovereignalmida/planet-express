"""T33 incident provenance, policy routing and stale-approval refusal."""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.agents import farnsworth as fw
from planet_express.application import command_service as command_module
from planet_express.application.command_service import CommandService
from planet_express.core.incidents import fingerprint, scan_id
from planet_express.core.state_models import MonitorSnapshot
from planet_express.core.store import IncidentSourceError, Store
from planet_express.execution import actions
from planet_express.integrations.notifier import FakeNotifier
from tests.binding_fakes import FakeBinder


def observation(condition="failing"):
    return {
        "fingerprint": fingerprint("container_health", "CASA_WEB"),
        "fingerprint_version": 1,
        "kind": "container_health",
        "resource": "CASA_WEB",
        "condition": condition,
        "severity": "HIGH" if condition == "failing" else None,
        "summary": "web is unhealthy" if condition == "failing" else "web is healthy",
        "details": {},
    }


def snapshot(timestamp="2026-09-18T12:00:00Z"):
    return MonitorSnapshot(timestamp=timestamp, mode="full", containers=[{
        "name": "CASA_WEB", "issue": "unhealthy", "health": "unhealthy",
        "status": "Up", "image": "web:latest", "restart_count": 0,
    }]).model_dump(mode="json")


def current_incident(store, monitor_path, timestamp="2026-09-18T12:00:00Z"):
    data = snapshot(timestamp)
    monitor_path.write_text(json.dumps(data))
    current_scan = scan_id(data)
    incident = store.reconcile_incidents(current_scan, timestamp, [observation()])[0]
    return incident, current_scan


def test_schema_three_upgrade_adds_incident_proposals_without_losing_rows(tmp_path):
    from planet_express.core.store import _SCHEMA

    path = tmp_path / "core.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(_SCHEMA)
        conn.execute("INSERT INTO events (ts, kind, payload) VALUES (1, 'before-upgrade', '{}')")
        conn.execute("DROP TABLE incident_proposals")
        conn.execute("PRAGMA user_version = 3")
    from planet_express.core.store import write_snapshot_marker

    write_snapshot_marker(path)
    Store(path).init()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='incident_proposals'"
        ).fetchone()
        assert conn.execute("SELECT kind FROM events").fetchone()[0] == "before-upgrade"


def test_incident_provenance_is_atomic_and_exact_pending_retry_dedups(tmp_path):
    store = Store(tmp_path / "core.db")
    store.init()
    incident = store.reconcile_incidents("a" * 64, "t", [observation()])[0]
    kwargs = {
        "action": actions.RESTART_SERVICE, "target_key": "media/web",
        "target": {"stack": "media", "service": "web", "container": "CASA_WEB"},
        "risk": "R1", "requested_via": "incident", "requested_by": "alice",
        "incident_id": incident["id"], "incident_scan_id": "a" * 64,
    }
    row, created = store.propose(**kwargs)
    retry, retry_created = store.propose(**kwargs)
    assert created and not retry_created and retry["id"] == row["id"]
    assert store.get_incident_proposal(row["id"]) == {
        "approval_id": row["id"], "incident_id": incident["id"], "scan_id": "a" * 64,
    }


def test_incident_proposal_listing_lazily_expires_pending_rows(tmp_path):
    now = [100.0]
    store = Store(tmp_path / "core.db", clock=lambda: now[0])
    store.init()
    incident = store.reconcile_incidents("a" * 64, "t", [observation()])[0]
    row, _ = store.propose(
        action=actions.RESTART_SERVICE, target_key="media/web",
        target={"stack": "media", "service": "web", "container": "CASA_WEB"},
        risk="R1", requested_via="incident", requested_by="alice", ttl_seconds=5,
        incident_id=incident["id"], incident_scan_id="a" * 64,
    )
    now[0] = 106.0
    proposals = store.list_incident_proposals(incident["id"])
    assert proposals[0]["id"] == row["id"]
    assert proposals[0]["status"] == "expired"
    assert store.list_events(row["id"])[-1]["kind"] == "approval.expired"


def test_incident_proposal_rejects_stale_and_unrelated_pending_rows(tmp_path):
    store = Store(tmp_path / "core.db")
    store.init()
    incident = store.reconcile_incidents("a" * 64, "t", [observation()])[0]
    store.propose(
        action=actions.RESTART_SERVICE, target_key="media/web",
        target={"stack": "media", "service": "web", "container": "CASA_WEB"},
        risk="R1", requested_via="telegram",
    )
    with pytest.raises(IncidentSourceError, match="another pending"):
        store.propose(
            action=actions.RESTART_SERVICE, target_key="media/web",
            target={"stack": "media", "service": "web", "container": "CASA_WEB"},
            risk="R1", requested_via="incident", requested_by="alice",
            incident_id=incident["id"], incident_scan_id="a" * 64,
        )
    store.reconcile_incidents("b" * 64, "new", [])
    with pytest.raises(IncidentSourceError, match="no longer current"):
        store.propose(
            action=actions.RESTART_SERVICE, target_key="other/web",
            target={"stack": "other", "service": "web", "container": "CASA_WEB"},
            risk="R1", requested_via="incident", requested_by="alice",
            incident_id=incident["id"], incident_scan_id="a" * 64,
        )


class IncidentEnv:
    def __init__(self, tmp_path):
        self.store = Store(tmp_path / "core.db")
        self.store.init()
        self.monitor = tmp_path / "monitor.json"
        self.incident, self.scan = current_incident(self.store, self.monitor)
        self.state = fw.PipelineState()
        self.notifier = FakeNotifier()
        self.argv = []
        self.identity_calls = []

        def identities(names, *, timeout):
            self.identity_calls.append((list(names), timeout))
            return {"CASA_WEB": ("media", "web")}

        self.service = CommandService(
            self.store, self.notifier, self.state, monitor_path=self.monitor,
            compose_identities=identities,
            resolve_target=lambda *args, **kwargs: actions.Target("media", "web", "CASA_WEB"),
            run_argv=lambda argv, timeout: self.argv.append(argv) or (0, "", ""),
            spawn=lambda fn, *args: fn(*args), restart_count=lambda container: 0,
            verify=lambda container, baseline: (True, "ok"), background=lambda fn: fn(),
            binder=FakeBinder(),
        )


def test_current_container_incident_proposes_typed_restart_and_releases_lock(tmp_path):
    env = IncidentEnv(tmp_path)
    result = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    assert result.ok and result.created
    row = env.store.get_approval(result.approval_id)
    assert (row["action"], row["requested_via"], row["requested_by"]) == (
        actions.RESTART_SERVICE, "incident", "alice",
    )
    assert env.store.get_incident_proposal(result.approval_id)["scan_id"] == env.scan
    assert env.state.mutation_owner is None
    listed = env.service.list_incidents(status="open", limit=20, timeout=4)
    assert listed[0]["hint"]["state"] == "awaiting_approval"


def test_incident_card_delivery_is_handed_off_before_releasing_mutation_lock(tmp_path):
    env = IncidentEnv(tmp_path)
    queued = []
    env.service._background = queued.append
    result = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    assert result.ok and len(queued) == 1
    assert env.state.mutation_owner is None
    assert env.service._proposal_card_lock.locked()
    assert env.notifier.approval_requests == []
    queued[0]()
    assert not env.service._proposal_card_lock.locked()
    assert len(env.notifier.approval_requests) == 1


def test_dashboard_decision_after_deferred_delivery_updates_new_card(tmp_path):
    env = IncidentEnv(tmp_path)
    queued = []
    env.service._background = queued.append
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    result = env.service.decide(proposal.approval_id, approve=False, decided_by="alice")
    assert result.outcome == "denied" and len(queued) == 2
    queued[0]()  # card delivery records its message ID
    queued[1]()  # finalizer reloads that ID before editing the card
    assert env.notifier.request_updates[-1][0] == 1


def test_execution_completion_after_deferred_delivery_updates_new_card(tmp_path):
    env = IncidentEnv(tmp_path)
    queued = []
    env.service._background = queued.append
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    result = env.service.decide(proposal.approval_id, approve=True, decided_by="alice")
    assert result.outcome == "started" and len(queued) == 3
    for task in queued:
        task()
    assert env.notifier.request_updates[-1][0] == 1
    assert "Verified good" in env.notifier.request_updates[-1][1]


def test_proposal_deadline_exhaustion_after_resolution_is_typed(tmp_path, monkeypatch):
    env = IncidentEnv(tmp_path)
    ticks = iter([0.0, 0.0, 5.0])
    monkeypatch.setattr(command_module.time, "monotonic", lambda: next(ticks))
    result = env.service.propose(
        actions.RESTART_SERVICE, "media", "web", requested_via="dashboard",
        requested_by="alice", timeout=4,
    )
    assert not result.ok and result.reason == "host slow, retry"
    assert env.store.list_pending() == []


def test_direct_execution_does_not_adopt_incident_linked_approval(tmp_path):
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    target = {"stack": "media", "service": "web", "container": "CASA_WEB"}
    direct = env.store.create_direct_execution(
        action=actions.RESTART_SERVICE, target_key="media/web", target=target,
        risk="R1", operator="alice", arrived_at=env.store._clock(),
    )
    assert direct["adopted"] is False
    assert direct["approval"]["id"] != proposal.approval_id
    assert env.store.get_approval(proposal.approval_id)["status"] == "pending"


def test_incident_proposal_is_busy_during_scan(tmp_path):
    env = IncidentEnv(tmp_path)
    assert env.state.try_start_run()
    result = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    assert not result.ok and "Busy" in result.reason
    assert env.store.list_pending() == []


def test_incident_proposal_refuses_if_typed_resolution_changes_container(tmp_path):
    env = IncidentEnv(tmp_path)
    env.service._resolve = lambda *args, **kwargs: actions.Target("media", "web", "CASA_OTHER")
    result = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    assert not result.ok and "does not match" in result.reason
    assert env.store.list_pending() == []


def test_an_approval_whose_incident_a_scan_resolved_never_executes(tmp_path, monkeypatch):
    """5.4.1: the scan that resolves the incident expires its proposal, so approving it later runs nothing."""
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    newer = snapshot("2026-09-18T13:00:00Z")
    env.monitor.write_text(json.dumps(newer))
    env.store.reconcile_incidents(scan_id(newer), newer["timestamp"], [observation("healthy")])
    result = env.service.decide(proposal.approval_id, approve=True, decided_by="alice")
    assert result.outcome == "expired" and env.store.list_executions(proposal.approval_id) == []
    assert env.argv == [] and env.state.mutation_owner is None


def test_stale_incident_approval_is_denied_after_lock_and_never_executes(tmp_path, monkeypatch):
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    newer = snapshot("2026-09-18T13:00:00Z")
    env.monitor.write_text(json.dumps(newer))
    # Still failing, but seen by a newer scan than the one the proposal was made from: its evidence is not current.
    env.store.reconcile_incidents(scan_id(newer), newer["timestamp"], [observation()])
    monkeypatch.setitem(
        actions.REGISTRY, actions.RESTART_SERVICE,
        actions.ActionSpec(actions.RESTART_SERVICE, "R4", "restart"),
    )

    result = env.service.decide(proposal.approval_id, approve=True, decided_by="alice")
    assert result.outcome == "refused"
    assert env.store.get_approval(proposal.approval_id)["status"] == "denied"
    assert env.store.list_executions(proposal.approval_id) == []
    assert env.argv == [] and env.state.mutation_owner is None
    assert env.store.list_events(proposal.approval_id)[-1]["kind"] == "approval.refused_stale_incident"


def test_incident_hints_batch_one_lookup_and_keep_unsupported_informational(tmp_path):
    env = IncidentEnv(tmp_path)
    other = {
        "fingerprint": fingerprint("disk_usage", "/"), "fingerprint_version": 1,
        "kind": "disk_usage", "resource": "/", "condition": "failing", "severity": "HIGH",
        "summary": "disk pressure", "details": {},
    }
    data = snapshot("2026-09-18T13:00:00Z")
    env.monitor.write_text(json.dumps(data))
    env.store.reconcile_incidents(scan_id(data), data["timestamp"], [observation(), other])
    rows = env.service.list_incidents(status="open", limit=20, timeout=4)
    hints = {row["kind"]: row["hint"]["state"] for row in rows}
    assert hints == {"container_health": "proposal_available", "disk_usage": "no_typed_remediation"}
    assert len(env.identity_calls) == 1 and env.identity_calls[0][0] == ["CASA_WEB"]


def _later_scan_without_the_incident(env, timestamp="2026-09-18T18:00:00Z"):
    data = snapshot(timestamp)
    env.monitor.write_text(json.dumps(data))
    later = scan_id(data)
    env.store.reconcile_incidents(later, timestamp, [])
    return later


def test_an_incident_the_latest_scan_did_not_see_can_be_dismissed(tmp_path):
    env = IncidentEnv(tmp_path)
    later = _later_scan_without_the_incident(env)
    listed = env.service.list_incidents(status="open", limit=20, timeout=4)
    assert listed[0]["hint"]["state"] == "not_observed"

    result = env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4)
    assert result.ok and env.state.mutation_owner is None
    row = env.store.get_incident(env.incident["id"])
    assert row["status"] == "resolved" and row["resolved_at"] is not None
    event = env.store.list_incident_events(env.incident["id"])[-1]
    assert (event["kind"], event["scan_id"], event["payload"]) == (
        "resolved", later, {"dismissed_by": "alice"})

    # The resource failing again reopens the same incident.
    env.store.reconcile_incidents("f" * 64, "2026-09-19T00:00:00Z", [observation()])
    assert env.store.get_incident(env.incident["id"])["status"] == "open"


def test_an_incident_the_latest_scan_saw_can_be_dismissed_and_reopens_if_still_failing(tmp_path):
    """5.3: operators can dismiss any open incident (e.g. after fixing by hand between scans);
    if the fault is still present, the next scan reopens it."""
    env = IncidentEnv(tmp_path)
    result = env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4)
    assert result.ok and env.state.mutation_owner is None
    assert env.store.get_incident(env.incident["id"])["status"] == "resolved"
    event = env.store.list_incident_events(env.incident["id"])[-1]
    assert event["kind"] == "resolved" and event["payload"] == {"dismissed_by": "alice"}

    env.store.reconcile_incidents("f" * 64, "2026-09-19T00:00:00Z", [observation()])
    assert env.store.get_incident(env.incident["id"])["status"] == "open"


def test_dismissing_an_incident_expires_its_pending_proposal(tmp_path):
    """5.4.1 (Gemini review): a pending restart proposal for a dismissed incident left NEEDS YOU with a card that could never be
    approved, and if the incident reopened it blocked a new proposal for the same target."""
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    assert proposal.ok and [a["id"] for a in env.store.list_pending()] == [proposal.approval_id]
    assert env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4).ok
    assert env.store.list_pending() == [] and env.store.get_approval(proposal.approval_id)["status"] == "expired"

    env.store.reconcile_incidents("f" * 64, "2026-09-19T00:00:00Z", [observation()])
    env.monitor.write_text(json.dumps(snapshot("2026-09-19T00:00:00Z")))
    listed = env.service.list_incidents(status="open", limit=20, timeout=4)
    assert listed[0]["hint"]["state"] != "awaiting_approval"


def test_a_dismissed_incidents_card_says_it_is_no_longer_needed(tmp_path):
    from planet_express.core.store import approval_outcome
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    card = env.store.get_approval(proposal.approval_id)["message_id"]
    assert card is not None
    assert env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4).ok
    assert env.notifier.request_updates[-1][0] == card and "no longer needed" in env.notifier.request_updates[-1][1]
    outcome = approval_outcome(env.store, env.store.get_approval(proposal.approval_id))
    assert outcome == ("superseded", "No longer needed: the incident was dismissed.")


def test_a_scan_that_sees_it_healthy_expires_its_pending_proposal(tmp_path):
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    env.store.reconcile_incidents("e" * 64, "2026-09-19T00:00:00Z", [observation("healthy")])
    assert env.store.get_incident(env.incident["id"])["status"] == "resolved"
    assert env.store.get_approval(proposal.approval_id)["status"] == "expired" and env.store.list_pending() == []


def test_a_repaired_incident_expires_its_pending_proposal_too(tmp_path):
    env = IncidentEnv(tmp_path)
    proposal = env.service.propose_incident(env.incident["id"], operator="alice", timeout=4)
    incident = env.store.get_incident(env.incident["id"])
    assert env.store.resolve_repaired_incidents(incident["kind"], [incident["resource"]], "ex1") == [incident["id"]]
    assert env.store.get_approval(proposal.approval_id)["status"] == "expired"


def test_dismissal_needs_a_current_full_scan(tmp_path):
    env = IncidentEnv(tmp_path)
    _later_scan_without_the_incident(env)
    env.monitor.write_text(json.dumps(snapshot("2026-09-18T19:00:00Z")))  # not reconciled yet
    result = env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4)
    assert not result.ok and "full scan" in result.reason
    assert env.service.list_incidents(status="open", limit=20, timeout=4)[0]["hint"]["state"] == (
        "fresh_scan_required")


def test_store_refuses_a_dismissal_against_a_superseded_scan(tmp_path):
    env = IncidentEnv(tmp_path)
    stale = _later_scan_without_the_incident(env)
    env.store.reconcile_incidents("e" * 64, "2026-09-18T20:00:00Z", [])
    assert env.store.dismiss_incident(env.incident["id"], stale, "alice") is False
    assert env.store.get_incident(env.incident["id"])["status"] == "open"


def test_dismissing_an_unknown_or_resolved_incident_is_refused(tmp_path):
    env = IncidentEnv(tmp_path)
    _later_scan_without_the_incident(env)
    assert env.service.dismiss_incident("0" * 12, operator="alice", timeout=4).reason == (
        "incident not found")
    assert env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4).ok
    again = env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4)
    assert not again.ok and "already resolved" in again.reason


def test_dismissal_is_busy_during_scan_and_releases_the_lock(tmp_path):
    env = IncidentEnv(tmp_path)
    _later_scan_without_the_incident(env)
    assert env.state.try_start_run()
    result = env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4)
    assert not result.ok and "Busy" in result.reason
    assert env.store.get_incident(env.incident["id"])["status"] == "open"


def test_a_dismissed_incident_heads_the_resolved_list(tmp_path):
    env = IncidentEnv(tmp_path)
    newer = dict(observation(), fingerprint=fingerprint("container_health", "CASA_NEW"),
                 resource="CASA_NEW")
    env.store.reconcile_incidents("d" * 64, "2026-09-18T13:00:00Z", [newer])
    env.store.reconcile_incidents("c" * 64, "2026-09-18T14:00:00Z",
                                  [dict(newer, condition="healthy", severity=None)])
    _later_scan_without_the_incident(env)
    assert env.service.dismiss_incident(env.incident["id"], operator="alice", timeout=4).ok
    resolved = env.store.list_incidents("resolved", 1)
    assert [row["id"] for row in resolved] == [env.incident["id"]]
