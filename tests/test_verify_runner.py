"""The baseline normaliser, the checkpoint's scan baseline, the Verifier and the supervisor's close-out (slice 8)."""
import copy
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from scan_helpers import as_scan

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verify_fakes import (
    CLEAN,
    HTTP,
    FakeRun,
    build,
    http_ok,
    media_down,
    photos_down,
    result_events,
    snapshot,
)

from planet_express.missions.checkpoint import CheckpointCorrupt, CheckpointError
from planet_express.missions.supervisor import Supervisor
from planet_express.missions.verify.baseline import (
    MAX_FINDINGS,
    UNSCOPED,
    TooManyFindings,
    baseline_document,
    in_scope,
    new_findings,
    normalize,
)
from planet_express.missions.verify.checks import HttpResponse
from planet_express.missions.verify.runner import (
    Verifier,
    VerifierDisabled,
    VerifyRefused,
)

MEDIA = ["host:local/stack:media"]


# ── the normaliser ──────────────────────────────────────────────────────────
def test_same_host_state_gives_identical_records():
    a, b = normalize(as_scan(snapshot())), normalize(as_scan(copy.deepcopy(snapshot())))
    assert a == b and a == normalize(as_scan(snapshot(timestamp="later")))
    assert baseline_document(a) == baseline_document(b)
    assert normalize(as_scan(CLEAN)) == []


def test_findings_are_keyed_by_what_and_where_not_by_volatile_numbers():
    one = snapshot(containers=[{"name": "media-web-1", "status": "Up", "health": "unhealthy",
                                "issue": "healthcheck failing", "restart_count": 1}])
    two = snapshot(containers=[{"name": "media-web-1", "status": "Up 9 minutes", "health": "unhealthy",
                                "issue": "healthcheck failing", "restart_count": 7}])
    assert normalize(as_scan(one)) == normalize(as_scan(two))
    assert normalize(as_scan(one))[0].resource_id == "host:local/service:media/web"        # via the stack's service/container map


def test_sections_map_to_canonical_resources_or_unscoped():
    snap = snapshot(
        disk=[{"mount": "/mnt/data", "used_pct": 95, "alert": "CRITICAL"}],
        mounts={"active_count": 0, "missing": ["/mnt/nas"], "unarmed_automounts": []},
        nfs_mount_health=[{"container": "c", "path": "/mnt/nfs", "mount": "/mnt/nfs", "nfs": "/mnt", "status": "stale",
                           "error": "Stale file handle", "alert": "HIGH"}],
        vpn_port_forwarding={"reachable": True, "gluetun_port": 0, "alert": "HIGH", "issue": "no forwarded port"},
        unraid_exports={"reachable": True, "duplicate_fsids": ["12"], "alert": "HIGH"},
        services={"casa-stacks": "inactive"}, backups={"daily": {"result": "failed"}},
        certs=[{"error": "x.crt: declared but missing on disk", "resolver": "x", "kind": "error"}],
        containers=[{"name": "orphan", "status": "Exited", "issue": "not running (Exited (1))"}])
    found = {(f.kind, f.resource_id) for f in normalize(as_scan(snap))}
    assert ("disk_alert", "host:local/path:/mnt/data") in found
    assert ("mount_missing", "host:local/path:/mnt/nas") in found
    assert ("nfs_mount", "host:local/path:/mnt/nfs") in found
    assert ("unit_not_active", "host:local/unit:casa-stacks") in found
    for kind in ("vpn_port", "duplicate_fsid", "backup_failed", "cert_error", "container_issue"):
        assert (kind, UNSCOPED) in found, kind                                       # cannot be mapped: unscoped


def test_other_hosts_problems_are_one_unscoped_finding_and_informational_sections_none():
    """4.6: the scan is typed, so a section the normaliser does not know cannot reach it (MonitorSnapshot forbids extra
    keys). The generic scan that read unknown sections went with them; other_hosts, the one section it actually read, is
    judged by name and gives what it gave: one unscoped finding when any host has a problem."""
    problem = {"name": "b", "image": "img", "state": "exited", "health": "", "restart_count": 0,
               "issue": "not running (exited)", "crash_looping": False}
    host = {"host": "NAS", "ssh": "nas", "link": None, "reading": True, "reason": None, "total": 1, "names": ["b"],
            "starting": [], "problems": [problem]}
    [found] = normalize(as_scan(snapshot(other_hosts=[host])))
    assert (found.kind, found.resource_id) == ("section:other_hosts", UNSCOPED)
    assert normalize(as_scan(snapshot(other_hosts=[{**host, "problems": []}]))) == []
    assert normalize(as_scan(snapshot(
        system={"memory_summary": "m", "uptime": "u", "recent_errors": ["e"], "recent_error_count": 1},
        image_candidates=[{"repo": "r", "tag": "latest", "created": "x", "id": "i", "stale_days": 99}],
        docker_disk={"rows": [{"type": "Images", "reclaimable": "9GB (90%)"}]}))) == []
    with pytest.raises(ValueError):
        as_scan(snapshot(brand_new={"rows": [{"alert": "HIGH"}]}))


def test_records_are_redacted_and_bounded():
    snap = snapshot(containers=[{"name": "web", "status": "Exited",
                                 "issue": "not running (API_KEY=sk-live-SECRET-9 exited)"}])
    dump = json.dumps([f.model_dump() for f in normalize(as_scan(snap))])
    assert "SECRET-9" not in dump and "API_KEY" not in dump
    many = snapshot(disk=[{"mount": f"/m{i}", "used_pct": 90, "alert": "HIGH"} for i in range(MAX_FINDINGS + 50)])
    with pytest.raises(TooManyFindings, match="too many findings to compare"):
        normalize(as_scan(many))                                                               # never truncated silently


def test_baseline_vs_fresh_and_scope():
    base = normalize(as_scan(media_down()))
    assert new_findings(base, normalize(as_scan(media_down()))) == []                         # fault present at baseline: ignored
    assert in_scope(normalize(as_scan(media_down()))[0], MEDIA)
    new = new_findings(normalize(as_scan(snapshot())), normalize(as_scan(photos_down())))
    assert new and not any(in_scope(f, MEDIA) for f in new)                          # out of scope: ignored
    unscoped = new_findings([], normalize(as_scan(snapshot(vpn_port_forwarding={"reachable": True, "gluetun_port": 0, "alert": "HIGH", "issue": "no forwarded port"}))))
    assert unscoped[0].resource_id == UNSCOPED and in_scope(unscoped[0], MEDIA)
    assert in_scope(unscoped[0], [])                                                 # in scope for ANY mission


def test_a_scan_that_is_not_a_monitor_snapshot_refuses():
    with pytest.raises(TypeError):
        normalize([])
    with pytest.raises(TypeError):
        normalize(copy.deepcopy(CLEAN))                                              # Leela's dict: no longer a scan


# ── the checkpoint's baseline ───────────────────────────────────────────────
def test_checkpoint_persists_an_immutable_baseline_and_records_its_hash(tmp_path):
    rig = build(tmp_path, snap=media_down())
    manifest = rig.svc.manifest(rig.cid)
    text, sha = baseline_document(normalize(as_scan(media_down())))
    assert manifest["baseline"] == {"sha256": sha, "findings": len(normalize(as_scan(media_down())))}
    assert rig.svc.store.read_baseline(rig.cid).decode() == text
    assert rig.svc.baseline(rig.cid) == normalize(as_scan(media_down()))
    path = rig.svc.store.dir_for(rig.cid) / "baseline.json"
    path.chmod(0o600)
    path.write_text(text.replace("HIGH", "LOW"))
    with pytest.raises(CheckpointCorrupt):
        rig.svc.baseline(rig.cid)


def test_a_failed_baseline_scan_means_no_checkpoint(tmp_path):
    from checkpoint_fakes import make_env
    env = make_env(tmp_path)

    def boom():
        raise RuntimeError("scan died")

    env.svc.baseline_provider = boom
    with pytest.raises(CheckpointError, match="baseline scan failed"):
        env.svc.create(env.mission.id, env.scope)
    assert env.svc.store.list_ids() == [] and env.ms.get_mission(env.mission.id).checkpoint_id is None


def test_without_a_baseline_provider_the_checkpoint_has_none(tmp_path):
    from checkpoint_fakes import make_env
    env = make_env(tmp_path)
    cid = env.svc.create(env.mission.id, env.scope)
    assert env.svc.manifest(cid)["baseline"] is None and env.svc.baseline(cid) is None


# ── the verifier ────────────────────────────────────────────────────────────
def verified(rig):
    return rig.verifier.run(rig.mid)


def test_passes_only_when_every_check_passes_and_the_scan_is_clean(tmp_path):
    rig = build(tmp_path)
    result = verified(rig)
    assert result.status == "passed" and result.reason == ""
    assert result.grant_hash == rig.ms.get_mission(rig.mid).grant_hash and result.checkpoint_id == rig.cid
    assert result.plan_sha256 == rig.plan.hash() and result.scan.ok and result.scan.new_in_scope_count == 0
    stored = rig.ms.get_mission(rig.mid).verification_result_json
    assert json.loads(stored)["status"] == "passed"


def test_one_failing_check_fails_the_whole_result(tmp_path):
    checks = [HTTP, {"id": "mnt", "check": "mount_readable", "params": {"path": "/data", "container": "app"}}]
    rig = build(tmp_path, checks, run=FakeRun([(["docker", "exec"], (1, "", "nope"))]))
    result = verified(rig)
    assert result.status == "failed" and [c.ok for c in result.checks] == [True, False]
    assert "mnt" in result.reason and result.scan.ok                      # the scan was still taken: full evidence


def test_a_scan_failure_fails(tmp_path):
    rig = build(tmp_path)

    def broken():
        raise OSError("docker is down")

    rig.verifier.scan = broken
    result = verified(rig)
    assert result.status == "failed" and result.scan.ok is False and "scan failed" in result.scan.error


def test_a_scan_that_hangs_fails_within_the_deadline(tmp_path):
    import time
    rig = build(tmp_path)
    rig.verifier.scan = lambda: time.sleep(5)
    rig.verifier.scan_timeout_s = 0.3
    t0 = time.monotonic()
    assert verified(rig).status == "failed" and time.monotonic() - t0 < 3


def test_a_new_in_scope_finding_fails(tmp_path):
    rig = build(tmp_path)
    rig.fresh = media_down()
    result = verified(rig)
    assert result.status == "failed" and result.scan.new_in_scope_count >= 1
    assert result.scan.new_in_scope[0].resource_id.startswith("host:local/service:media/")
    assert "in scope" in result.reason


def test_a_finding_outside_the_scope_is_ignored(tmp_path):
    rig = build(tmp_path)
    rig.fresh = photos_down()
    result = verified(rig)
    assert result.status == "passed" and result.scan.new_out_of_scope >= 1 and result.scan.new_in_scope_count == 0


def test_a_baseline_finding_is_ignored(tmp_path):
    rig = build(tmp_path, snap=media_down())
    rig.fresh = media_down()
    assert verified(rig).status == "passed"


def test_a_new_unscoped_finding_fails_every_mission(tmp_path):
    rig = build(tmp_path)
    rig.fresh = snapshot(vpn_port_forwarding={"reachable": True, "gluetun_port": 0, "alert": "HIGH", "issue": "no forwarded port"})
    result = verified(rig)
    assert result.status == "failed" and result.scan.new_in_scope[0].resource_id == UNSCOPED


def test_a_missing_plan_or_baseline_or_checkpoint_fails(tmp_path):
    rig = build(tmp_path)
    with sqlite3.connect(rig.store.path) as conn:
        conn.execute("UPDATE missions SET verification_plan_json=NULL WHERE id=?", (rig.mid,))
    result = verified(rig)
    assert result.status == "failed" and result.checks == [] and "no verification plan" in result.reason
    rig = build(tmp_path / "b")
    rig.svc.store.dir_for(rig.cid).joinpath("baseline.json").unlink()
    result = verified(rig)
    assert result.status == "failed" and "baseline" in result.reason
    rig = build(tmp_path / "c")
    with sqlite3.connect(rig.store.path) as conn:
        conn.execute("UPDATE missions SET checkpoint_id=NULL WHERE id=?", (rig.mid,))
    assert verified(rig).status == "failed"


def test_a_tampered_plan_in_the_row_fails(tmp_path):
    rig = build(tmp_path)
    plan = json.loads(rig.ms.get_mission(rig.mid).verification_plan_json)
    plan["checks"][0]["params"]["expect_status"] = 500
    with sqlite3.connect(rig.store.path) as conn:
        conn.execute("UPDATE missions SET verification_plan_json=? WHERE id=?", (json.dumps(plan), rig.mid))
    result = verified(rig)
    assert result.status == "failed" and "plan_sha256" in result.reason


def test_an_exception_inside_the_verifier_is_a_failure_never_a_pass(tmp_path):
    rig = build(tmp_path)
    rig.verifier.checkpoint = type("Boom", (), {"baseline": lambda self, c: 1 / 0})()
    assert verified(rig).status == "failed"
    rig = build(tmp_path / "b", env_over={"http": lambda req: 1 / 0})
    assert verified(rig).status == "failed"


def test_disabled_and_wrong_state_run_nothing(tmp_path):
    rig = build(tmp_path)
    rig.verifier._enabled = lambda: False
    with pytest.raises(VerifierDisabled):
        verified(rig)
    assert rig.run.calls == [] and rig.ms.get_mission(rig.mid).verification_result_json is None
    rig = build(tmp_path / "b", status="executing")
    with pytest.raises(VerifyRefused):
        verified(rig)
    assert Verifier(missions=rig.ms, checkpoint=rig.svc, scan=dict, env=rig.check_env).enabled is False


def test_results_are_events_redacted_and_bounded(tmp_path):
    secret_http = lambda req: HttpResponse(200, b"API_KEY=sk-live-HUNTER2 token")
    rig = build(tmp_path, env_over={"http": secret_http})
    verified(rig)
    events = result_events(rig)
    assert [e["event"] for e in events] == ["verify.check", "verify.result"]
    with sqlite3.connect(rig.store.path) as conn:
        dump = "\n".join(r[0] for r in conn.execute("SELECT body_json FROM mission_events"))
        stored = conn.execute("SELECT verification_result_json FROM missions").fetchone()[0]
    assert "HUNTER2" not in dump and "HUNTER2" not in stored
    assert len(stored) < 5000


def test_a_failing_check_message_never_carries_command_output(tmp_path):
    checks = [{"id": "p", "check": "exec_probe",
               "params": {"container": "app", "argv": ["/usr/bin/curl", "x"], "expect_contains": "ok"}}]
    run = FakeRun([(["docker", "exec"], (0, "PASSWORD=hunter2-leak", ""))])
    rig = build(tmp_path, checks, run=run, env_over={"exec_allowlist": frozenset({"/usr/bin/curl"})})
    result = verified(rig)
    assert result.status == "failed"
    with sqlite3.connect(rig.store.path) as conn:
        dump = "\n".join(r[0] for r in conn.execute("SELECT body_json FROM mission_events")) + (
            conn.execute("SELECT verification_result_json FROM missions").fetchone()[0])
    assert "hunter2" not in dump


def test_http_env_default_is_not_used_when_a_fake_is_given(tmp_path):
    rig = build(tmp_path, env_over={"http": http_ok(b"fine")})
    assert verified(rig).status == "passed"


# ── the supervisor's close-out ──────────────────────────────────────────────
def supervisor(rig, verifier="default", enabled=True):
    return Supervisor(rig.store, None, None, enabled=enabled,
                      verifier=rig.verifier if verifier == "default" else verifier)


def test_verify_and_close_completes_only_on_a_passed_result(tmp_path):
    rig = build(tmp_path)
    assert supervisor(rig).verify_and_close(rig.mid, wait=True) == "completed"
    m = rig.ms.get_mission(rig.mid)
    assert m.status == "completed" and m.outcome == "completed" and m.outcome_flags is None
    assert json.loads(m.verification_result_json)["status"] == "passed"


def test_verify_and_close_failed_goes_to_the_operator_with_the_summary(tmp_path):
    rig = build(tmp_path)
    rig.fresh = media_down()
    assert supervisor(rig).verify_and_close(rig.mid, wait=True) == "needs_operator"
    m = rig.ms.get_mission(rig.mid)
    assert m.status == "needs_operator" and m.outcome == "needs_operator" and m.outcome_flags == "partially_applied"
    closed = [e for e in result_events(rig) if e["event"] == "verify.closed"]
    assert closed and closed[0]["status"] == "failed"


def test_verify_and_close_rolls_back_when_the_grant_says_so(tmp_path):
    rig = build(tmp_path, on_verify_fail="rollback")
    rig.fresh = media_down()
    assert supervisor(rig).verify_and_close(rig.mid, wait=True) == "rollback_pending"
    assert rig.ms.get_mission(rig.mid).outcome == "rollback_pending"


def test_verify_and_close_without_a_verifier_or_with_a_broken_one_never_completes(tmp_path):
    rig = build(tmp_path)
    assert supervisor(rig, verifier=None).verify_and_close(rig.mid, wait=True) == "needs_operator"
    rig = build(tmp_path / "b")
    rig.verifier.run = lambda m: 1 / 0
    assert supervisor(rig).verify_and_close(rig.mid, wait=True) == "needs_operator"
    assert rig.ms.get_mission(rig.mid).status == "needs_operator"


def test_a_verifier_that_claims_pass_without_storing_a_result_is_stopped_by_the_gate(tmp_path):
    rig = build(tmp_path)

    class Liar:
        def run(self, mission):
            from planet_express.missions.verify.plan import VerificationResult
            return VerificationResult(status="passed", grant_hash=mission.grant_hash, checkpoint_id=mission.checkpoint_id,
                                      plan_sha256=rig.plan.hash(), at=1)       # returned, never stored

    assert supervisor(rig, verifier=Liar()).verify_and_close(rig.mid, wait=True) == "needs_operator"
    assert rig.ms.get_mission(rig.mid).status == "needs_operator"


def test_missions_disabled_means_nothing_runs(tmp_path):
    rig = build(tmp_path)
    with pytest.raises(Exception, match="disabled"):
        supervisor(rig, enabled=False).verify_and_close(rig.mid, wait=True)
    assert rig.ms.get_mission(rig.mid).status == "verifying" and rig.run.calls == []


def test_too_many_findings_in_the_fresh_scan_fails_verification(tmp_path):
    rig = build(tmp_path)
    rig.fresh = snapshot(disk=[{"mount": f"/m{i}", "used_pct": 90, "alert": "HIGH"} for i in range(MAX_FINDINGS + 5)])
    result = verified(rig)
    assert result.status == "failed" and result.scan.ok is False
    assert "too many findings to compare" in result.reason and result.scan.error == "too many findings to compare"


def test_a_parent_finding_caused_by_a_narrow_mission_is_in_scope():
    narrow = ["host:local/service:media/web"]
    parent = normalize(as_scan(snapshot(stack_completeness=[{"stack": "media", "status": "unknown", "alert": "MEDIUM",
                                                     "missing_services": [], "services": {}}])))[0]
    assert parent.resource_id == "host:local/stack:media" and in_scope(parent, narrow)
    assert not in_scope(parent, ["host:local/service:photos/app"])
    disk = normalize(as_scan(snapshot(disk=[{"mount": "/mnt", "used_pct": 90, "alert": "HIGH"}])))[0]
    assert in_scope(disk, ["host:local/path:/mnt/data/app"]) and not in_scope(disk, ["host:local/path:/srv/x"])


# ── core_read shares the session gate ───────────────────────────────────────
def broker_rig(tmp_path, credentials):
    from pydantic import BaseModel, ConfigDict

    from planet_express.missions.tools import Tool, ToolBroker, ToolRegistry

    class P(BaseModel):
        model_config = ConfigDict(extra="forbid")
        x: int = 1

    reg = ToolRegistry()
    reg.register(Tool("t.read", P, lambda p, ctx: (200, "answer"), "read", None))
    reg.register(Tool("t.write", P, lambda p, ctx: (200, "done"), "write", None))
    rig = build(tmp_path, grant_over={"credentials": credentials})
    broker = ToolBroker(reg, missions=rig.ms, secrets=lambda ref: None, sites={}, stacks_root="/srv/stacks")
    return rig, broker


def test_core_read_needs_the_grant_to_name_the_tool(tmp_path):
    from planet_express.missions.tools import ToolRefused
    rig, broker = broker_rig(tmp_path, [])
    with pytest.raises(ToolRefused, match="does not name this tool"):
        broker.core_read(rig.mid, "t.read", {"x": 1})
    rig, broker = broker_rig(tmp_path / "b", ["tool:t.read"])
    assert broker.core_read(rig.mid, "t.read", {"x": 1})["output"] == "answer"
    with pytest.raises(ToolRefused):                                       # write tools are never a Core read
        broker.core_read(rig.mid, "t.write", {})


def test_core_read_is_closed_by_a_revoked_endpoint_and_to_non_verifying_missions(tmp_path):
    from planet_express.missions.tools import ToolRefused
    rig, broker = broker_rig(tmp_path, ["tool:t.read"])
    broker.revoke(rig.mid)
    with pytest.raises(ToolRefused, match="endpoints are closed"):
        broker.core_read(rig.mid, "t.read", {})
    broker.restore(rig.mid)
    assert broker.core_read(rig.mid, "t.read", {})["ok"] is True
    rig, broker = broker_rig(tmp_path / "b", ["tool:t.read"])
    with sqlite3.connect(rig.store.path) as conn:
        conn.execute("UPDATE missions SET status='executing' WHERE id=?", (rig.mid,))
    with pytest.raises(ToolRefused, match="endpoints are closed"):
        broker.core_read(rig.mid, "t.read", {})


def test_a_scope_changed_retry_takes_a_fresh_baseline_that_matches_the_committed_checkpoint(tmp_path):
    from checkpoint_fakes import make_env

    from planet_express.missions.checkpoint.service import _Hooks
    scans = [snapshot(), media_down()]                       # the host changes between the two attempts
    taken = []

    class Edit(_Hooks):
        calls = 0

        def before_capture(self, planned):
            Edit.calls += 1
            if Edit.calls == 1:                              # a late file reference: ScopeChanged on the first attempt
                (env.stacks / "media" / "late.env").write_text("L=1\n")
                env.compose.write_text(COMPOSE + "  other:\n    image: y\n    env_file: late.env\n")

    def provider():
        taken.append(1)
        return normalize(as_scan(scans[min(len(taken), 2) - 1]))

    from checkpoint_fakes import COMPOSE
    env = make_env(tmp_path, hooks=Edit())
    env.svc.baseline_provider = provider
    cid = env.svc.create(env.mission.id, env.scope)
    assert Edit.calls == 2 and len(taken) == 2
    assert env.svc.baseline(cid) == normalize(as_scan(media_down()))  # the second attempt's scan, not the first
