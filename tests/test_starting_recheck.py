"""5.2.1: a container still starting is not wrong yet. A scan that caught one looks again soon, the stack opens no incident
for it, and NEEDS YOU does not list it; a container still starting past its grace is still reported, as failing."""
import os
import sys
from pathlib import Path
from typing import ClassVar

import pytest
from scan_helpers import as_scan

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.agents import bender, farnsworth as fw
from planet_express.core.incidents import observations_from_snapshot
from planet_express.integrations.notifier import FakeNotifier
from planet_express.web import dashboard_data as dd


class FakeTimer:
    made: ClassVar[list] = []

    def __init__(self, seconds, fn, args=()):
        self.seconds, self.fn, self.args, self.started, self.daemon = seconds, fn, args, False, False
        FakeTimer.made.append(self)

    def start(self):
        self.started = True

    def fire(self):
        self.fn(*self.args)


@pytest.fixture
def state():
    FakeTimer.made = []
    s = fw.PipelineState(maintenance=lambda: None)
    s._make_timer = FakeTimer
    s.wishes = []
    s.request_rescan = lambda reason: s.wishes.append(reason)
    return s


# ── the re-check ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_scan_that_saw_a_container_starting_looks_again_once():
    s = fw.PipelineState(maintenance=lambda: None)
    FakeTimer.made = []
    s._make_timer = FakeTimer
    started = []
    s.set_rescan_starter(lambda: started.append(1))
    s.recheck_starting(["CASA_TA"])
    s.recheck_starting(["CASA_TA", "CASA_IMMICH"])          # a second scan while one is pending: no second timer
    (timer,) = FakeTimer.made
    assert timer.started and timer.daemon and timer.seconds == fw.PipelineState.STARTING_RECHECK_SECONDS
    timer.fire()
    assert started == [1]                                   # through the ordinary quiet re-scan
    s.recheck_starting(["CASA_TA"])                         # that re-scan still saw it: one more
    assert len(FakeTimer.made) == 2


def test_nothing_starting_arms_nothing_and_resets_the_count(state):
    state.recheck_starting([])
    assert FakeTimer.made == []
    for _ in range(fw.PipelineState.STARTING_RECHECK_LIMIT):
        state.recheck_starting(["CASA_STUCK"])
        FakeTimer.made[-1].fire()
    state.recheck_starting(["CASA_STUCK"])                  # a healthcheck that never settles: the re-checks stop
    assert len(FakeTimer.made) == fw.PipelineState.STARTING_RECHECK_LIMIT
    assert state.wishes[0] == "CASA_STUCK was still starting"
    state.recheck_starting([])
    state.recheck_starting(["CASA_TA"])
    assert len(FakeTimer.made) == fw.PipelineState.STARTING_RECHECK_LIMIT + 1


def test_many_starting_are_named_briefly(state):
    state.recheck_starting(["A", "B", "C", "D", "E"])
    FakeTimer.made[0].fire()
    assert state.wishes == ["A, B, C +2 was still starting"]


def test_the_full_scan_asks_with_the_containers_inside_their_grace(monkeypatch, tmp_path):
    monkeypatch.setattr(fw.config, "STATE_MONITOR", tmp_path / "monitor.json")
    monkeypatch.setattr(fw.config, "STATE_STATUS", tmp_path / "run_status.json")
    monkeypatch.setattr(fw.config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(fw, "_start_icon_warm", lambda containers: None)
    monitor = as_scan({"containers": [
        {"name": "CASA_TA", "status": "Up 14 seconds (health: starting)", "health": "starting"},
        {"name": "CASA_SLOW", "status": "Up 9 minutes (health: starting)", "health": "starting",
         "issue": "healthcheck still initialising after 540s (expected within ~120s)"},
        {"name": "CASA_OK", "status": "Up 2 days (healthy)", "health": "healthy"}]})
    monkeypatch.setattr(fw.leela, "run_full", lambda: monitor)
    monkeypatch.setattr(fw, "maybe_run_safe_prune", lambda *a: False)
    monkeypatch.setattr(fw.hermes, "analyze", lambda m: {"findings": []})
    monkeypatch.setattr(fw.hermes, "save_findings", lambda f: None)
    seen = []
    s = fw.PipelineState(maintenance=lambda: None)
    s.recheck_starting = seen.append
    fw.run_pipeline(FakeNotifier(), s, "full")
    assert seen == [["CASA_TA"]]                            # CASA_SLOW is past its grace: reported, not waited on


# ── incidents ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _stack(**services):
    return {"stack": "media", "status": "complete", "expected_count": len(services), "present_count": len(services),
            "services": {name: {"status": status, "state": st, "container": f"C_{name}"}
                         for name, (status, st) in services.items()}}


@pytest.mark.parametrize("services, expected", [
    ({"ta": ("unknown", "running(starting)"), "es": ("healthy", "running(healthy)")}, ("unknown", None)),
    ({"ta": ("unknown", "running(starting),running(healthy)")}, ("unknown", None)),
    ({"ta": ("unknown", "running(starting),running(unhealthy)")}, ("unknown", "MEDIUM")),
    ({"ta": ("unknown", "absent")}, ("unknown", "MEDIUM")),
    ({"ta": ("healthy", "running(healthy)")}, ("healthy", None)),
])
def test_a_stack_whose_only_unknown_is_a_starting_member_opens_no_incident(services, expected):
    (row,) = [o for o in observations_from_snapshot(as_scan({"stack_completeness": [_stack(**services)]}))
              if o.kind == "stack_completeness"]
    assert (row.condition, row.severity) == expected


def test_an_unreadable_stack_or_one_with_an_alert_still_says_so():
    unreadable = {"stack": "boot", "status": "unknown", "alert": "MEDIUM", "error": "unreadable"}
    alerted = {**_stack(ta=("unknown", "running(starting)")), "alert": "HIGH"}
    rows = {o.resource: o for o in observations_from_snapshot(as_scan({"stack_completeness": [unreadable]}))
            if o.kind == "stack_completeness"}
    assert rows["boot"].severity == "MEDIUM"
    (row,) = [o for o in observations_from_snapshot(as_scan({"stack_completeness": [alerted]}))
              if o.kind == "stack_completeness"]
    assert row.severity == "HIGH"


# ── NEEDS YOU ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _tile(*members):
    t = {"name": "media", "key": "media", "members": list(members), "total": len(members),
         "up": sum(1 for m in members if m["level"] in ("ok", "warn")), "level": "ok", "remote": False,
         "host": None, "ssh": None, "note": None}
    return dd.tally_stack(t)


def _m(level, word, service):
    return {"level": level, "word": word, "service": service, "container": f"C_{service.upper()}"}


def _faults(*tiles):
    return dd.summarize_faults({"stack_tiles": list(tiles), "traefik": {"available": False, "routers": []}}, [], now=0)


def test_a_stack_whose_only_trouble_is_a_starting_member_is_not_on_needs_you():
    starting = _tile(_m("ok", "", "es"), _m("warn", "starting", "ta"))
    assert starting["level"] == "warn"                      # the tile still shows it
    assert _faults(starting) == []


def test_a_starting_member_beside_a_real_problem_is_still_listed():
    mixed = _tile(_m("warn", "starting", "ta"), _m("warn", "degraded", "redis"))
    (item,) = _faults(mixed)
    assert item["title"] == "media: ta, redis not healthy"
    down = _tile(_m("warn", "starting", "ta"), _m("crit", "down", "es"))
    assert [i["level"] for i in _faults(down)] == ["crit"]


# ── the diagnostic pre-check ─────────────────────────────────────────────────────────────────────────────────────────────
def test_an_unbalanced_quote_is_refused_not_raised(monkeypatch):
    monkeypatch.setattr(bender, "run_argv", lambda argv, timeout=None: (0, "", ""))
    monkeypatch.setattr(bender, "_log_step", lambda *a, **k: None)
    with pytest.raises(bender.DiagnosticNotAllowed, match="could not be parsed"):
        bender.run_diagnostic("docker logs --tail 50 'CASA_TA")
    with pytest.raises(bender.DiagnosticNotAllowed, match="could not be parsed"):
        bender.run_diagnostic('docker inspect --format "{{.State.Status}} CASA_TA')


def test_the_pre_check_carries_on_after_a_command_it_could_not_read(monkeypatch):
    monkeypatch.setattr(bender, "run_argv", lambda argv, timeout=None: (0, "ok", ""))
    monkeypatch.setattr(bender, "_log_step", lambda *a, **k: None)
    evidence = []
    out = fw._run_diagnostic_tool("docker logs --tail 50 'CASA_TA", evidence)
    assert out.startswith("REJECTED:") and evidence == []
    fw._run_diagnostic_tool("docker logs --tail 50 CASA_TA", evidence)
    assert [e["command"] for e in evidence] == ["docker logs --tail 50 CASA_TA"]
