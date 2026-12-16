"""5.2 known repairs (docs/designs/v5.2-known-repairs.md): the `repair` origin's one shape, the typed NFS check, the repairer's
loop, NEEDS YOU for what it could not fix, the incident page's line, and lessons recalled by incident kind."""
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.application import known_repairs as kr
from planet_express.application.command_service import AutomaticResult
from planet_express.core import config
from planet_express.core.incidents import _observation
from planet_express.core.store import Store
from planet_express.execution import actions, engine, policy, runbook as runbooks
from tests.test_engine import Svc, container_step, execution, runbook, service_step

NOW = 1_800_000_000.0


def repair_runbook(check_service="sonarr", restart=None, check_paths=("/podcasts",)):
    restart = restart or service_step()
    check = container_step("check.nfs_path", {"paths": list(check_paths)}, service=check_service)
    return runbook(restart, check)


# ── policy: one shape, local, unguarded ─────────────────────────────────────────────────────────────────────────────────────
def test_repair_runs_its_one_shape_unattended_and_nothing_else():
    decision = policy.decide_runbook(repair_runbook(), "repair")
    assert decision.allowed and decision.automatic and not decision.needs_approval
    assert policy.decide_runbook(runbook(service_step()), "repair").allowed is False                     # restart alone
    assert policy.decide_runbook(repair_runbook(check_service="radarr"), "repair").allowed is False      # another container
    assert policy.decide_runbook(runbook(service_step("service.stop"),
                                         container_step("check.nfs_path", {"paths": ["/x"]})), "repair").allowed is False
    planner = policy.decide_runbook(repair_runbook(), "planner")
    assert planner.allowed and planner.needs_approval and not planner.automatic       # the shape is automatic only as `repair`


def test_repair_never_touches_a_network_guarded_service(monkeypatch):
    monkeypatch.setattr(actions, "is_network_guarded", lambda stack, service="": stack == "media")
    decision = policy.decide_runbook(repair_runbook(), "repair")
    assert not decision.allowed and "network-guarded" in decision.reason


def test_repair_may_not_act_on_another_host():
    assert "repair" not in policy.REMOTE_ORIGINS


# ── the typed check ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_nfs_check_reads_each_folder_in_the_container_and_retries(tmp_path, monkeypatch):
    svc = Svc(tmp_path)
    calls = []
    answers = {"/podcasts": iter([(1, "", "Stale file handle"), (0, "", "")]), "/books": iter([(0, "", "")])}

    def run_argv(argv, timeout):
        calls.append(argv)
        return next(answers[argv[-1]])
    monkeypatch.setattr(engine.bender, "run_argv", run_argv)
    monkeypatch.setattr(engine, "NFS_CHECK_RETRY_SECONDS", 0)
    ex = execution(svc)
    result = engine.RunbookEngine(svc).run(ex, runbook(container_step("check.nfs_path", {"paths": ["/podcasts", "/books"]})),
                                           origin="repair")
    assert result.status == "passed"
    assert calls[0] == ["docker", "exec", "media-sonarr-1", "timeout", "8", "stat", "/podcasts"] and len(calls) == 3


def test_a_folder_that_stays_stale_fails_the_check(tmp_path, monkeypatch):
    svc = Svc(tmp_path)
    monkeypatch.setattr(engine.bender, "run_argv", lambda argv, timeout: (1, "", "Stale file handle"))
    monkeypatch.setattr(engine, "NFS_CHECK_RETRY_SECONDS", 0)
    ex = execution(svc)
    result = engine.RunbookEngine(svc).run(ex, runbook(container_step("check.nfs_path", {"paths": ["/podcasts"]})),
                                           origin="repair")
    assert result.status == "failed" and "still cannot read /podcasts" in svc._store.list_steps(ex)[0]["reason"]


def test_the_check_takes_one_to_twenty_absolute_paths():
    for bad in ([], ["relative"], ["/a/../b"], [f"/p{i}" for i in range(21)]):
        with pytest.raises(ValueError):
            runbooks.CheckNfsPathParams.model_validate({"paths": bad})


# ── the repairer ────────────────────────────────────────────────────────────────────────────────────────────────────────────
class State:
    def __init__(self, state="idle", owner=None):
        self.state, self.mutation_owner, self.taken = state, owner, []

    def try_begin_mutation(self, owner, **_):
        if self.mutation_owner is not None:
            return False
        self.mutation_owner = owner
        self.taken.append(owner)
        return True

    def end_mutation(self, owner, **_):
        assert self.mutation_owner == owner
        self.mutation_owner = None


class Commands:
    def __init__(self, outcome="passed", reason="ok", build_error=None):
        self.outcome, self.reason, self.build_error, self.runs = outcome, reason, build_error, []

    def build_nfs_repair(self, container, paths):
        if self.build_error:
            raise self.build_error
        return ("runbook", container, tuple(paths))

    def run_automatic(self, runbook, *, origin, target_key):
        self.runs.append((runbook, origin, target_key))
        return AutomaticResult(self.outcome, self.reason, "ex1")


class Events:
    def __init__(self):
        self.events, self.resolved = [], []

    def record_event(self, kind, *, execution_id=None, **payload):
        self.events.append({"kind": kind, "execution_id": execution_id, "payload": payload, "ts": NOW})

    def resolve_repaired_incidents(self, kind, resources, execution_id):
        self.resolved.append((kind, resources, execution_id))

    def recent_events(self, kind, since):
        return [e for e in self.events if e["kind"] == kind and e["ts"] >= since]


class Notifier:
    def __init__(self):
        self.sent = []

    def notify(self, text):
        self.sent.append(text)


def probe_rows(*rows):
    return lambda: [SimpleNamespace(container=c, path=p, status=s) for c, p, s in rows]


def repairer(commands=None, state=None, rows=(("CASA_ABS", "/podcasts", "stale"),)):
    store, notifier = Events(), Notifier()
    r = kr.NfsRepairer(state or State(), store, commands or Commands(), notifier, probe=probe_rows(*rows), clock=lambda: NOW)
    return r, store, notifier


def test_a_stale_folder_is_restarted_read_again_resolved_and_said():
    commands = Commands()
    r, store, notifier = repairer(commands, rows=(("CASA_ABS", "/podcasts", "stale"), ("CASA_ABS", "/books", "stale"),
                                                  ("CASA_ABS", "/music", "ok"), ("CASA_TA", "/youtube", "timeout")))
    assert r.run_once() == {"CASA_ABS": "passed"}                    # a timeout is the server, not the bind: no restart
    assert commands.runs == [(("runbook", "CASA_ABS", ("/books", "/podcasts")), "repair", "repair:nfs:CASA_ABS")]
    assert store.resolved == [("nfs_mount", ["CASA_ABS:/books", "CASA_ABS:/podcasts"], "ex1")]
    assert store.events[0]["payload"]["outcome"] == "passed" and "PE restarted CASA_ABS" in notifier.sent[0]


def test_nothing_is_probed_or_restarted_while_the_host_is_busy():
    for state in (State("running"), State(owner="zoidberg-patchnow")):
        commands = Commands()
        r, _store, _n = repairer(commands, state=state)
        assert r.run_once() == {} and commands.runs == []


def test_a_refusal_is_recorded_once_an_hour_not_every_probe():
    r, store, notifier = repairer(Commands("refused", "cooling down: last attempt 3m ago, cooldown 30m"))
    r.run_once()
    r.run_once()
    assert len(store.events) == 1 and len(notifier.sent) == 1 and store.resolved == []


def test_a_container_pe_cannot_restart_is_a_refusal_not_a_crash():
    r, store, _n = repairer(Commands(build_error=actions.TargetError("CASA_X is not a Compose service PE can restart")))
    assert r.run_once() == {"CASA_ABS": "refused"} and "not a Compose service" in store.events[0]["payload"]["reason"]


# ── NEEDS YOU and the incident page ─────────────────────────────────────────────────────────────────────────────────────────
def test_needs_you_lists_a_repair_that_did_not_fix_it_until_one_does(monkeypatch):
    monkeypatch.setattr(config.INCIDENTS.auto_repair, "restart_only", ["CASA_TA"])
    store = Events()
    store.record_event(kr.EVENT, execution_id="e1", container="CASA_ABS", paths=["/podcasts"], outcome="failed",
                       reason="CASA_ABS still cannot read /podcasts")
    store.record_event(kr.EVENT, execution_id=None, container="CASA_TA", paths=["/youtube"], outcome="refused",
                       reason="attempt cap reached")
    items = kr.failed_repairs(store, now=NOW)
    assert [i["container"] for i in items] == ["CASA_ABS", "CASA_TA"]
    assert items[0]["fix_href"] == "/console?repair=CASA_ABS&path=%2Fpodcasts" and items[1]["fix_href"] is None
    store.record_event(kr.EVENT, execution_id="e2", container="CASA_ABS", paths=["/podcasts"], outcome="passed", reason="")
    assert [i["container"] for i in kr.failed_repairs(store, now=NOW)] == ["CASA_TA"]


def test_the_incident_page_says_pe_knows_this_one_and_its_record():
    store = Events()
    for outcome in ("passed", "passed", "failed"):
        store.record_event(kr.EVENT, container="CASA_ABS", paths=["/podcasts"], outcome=outcome, reason="")
    hint = kr.incident_hint({"kind": "nfs_mount", "resource": "CASA_ABS:/podcasts"}, store, now=NOW)
    assert hint["state"] == "known_repair" and "PE does it on its own" in hint["message"]
    assert "Restarted 3 times in 30 days; 2 of them worked." in hint["message"]
    assert hint["fix_href"] == "/console?repair=CASA_ABS&path=%2Fpodcasts"


def test_the_store_resolves_what_a_repair_fixed_and_names_the_run(tmp_path):
    store = Store(tmp_path / "db.sqlite", clock=lambda: NOW)
    store.init()
    stale = _observation("nfs_mount", "CASA_ABS:/podcasts", "failing", "HIGH", "Stale file handle")
    store.reconcile_incidents("a" * 64, "t", [stale.as_dict()])
    assert store.resolve_repaired_incidents("nfs_mount", ["CASA_ABS:/podcasts", "CASA_ABS:/gone"], "ex9") != []
    (row,) = store.list_incidents()
    assert row["status"] == "resolved"
    events = store.list_incident_events(row["id"])
    assert events[-1]["kind"] == "resolved" and '"repaired_by": "ex9"' in str(events[-1]["payload"]).replace("'", '"')


def test_needs_list_counts_failed_repairs(tmp_path, monkeypatch):
    from planet_express.integrations import rpc
    monkeypatch.setattr(rpc, "NEEDS_TTL_S", -1.0)
    store = Store(tmp_path / "db.sqlite", clock=lambda: NOW)
    store.init()
    store.record_event(kr.EVENT, container="CASA_ABS", paths=["/podcasts"], outcome="failed", reason="still stale")
    monkeypatch.setattr(kr.time, "time", lambda: NOW)
    out = rpc.build_core_handlers(None, store)["needs.list"]({})
    assert [r["container"] for r in out["repairs"]] == ["CASA_ABS"] and out["count"] == 1


def test_the_strip_lists_a_failed_repair_with_the_fix_and_the_console_opens_with_it(monkeypatch):
    from test_overview_bridge import _page, card

    from planet_express.web import scruffy
    monkeypatch.setattr(scruffy.casa_scruffy_net, "fetch_traefik_routers", lambda: {"available": True, "routers": []})
    repair = {"container": "CASA_ABS", "paths": ["/podcasts"], "outcome": "failed", "reason": "still stale",
              "execution_id": "ex1", "at": "", "fix_href": "/console?repair=CASA_ABS&path=%2Fpodcasts"}
    page = _page((card("here", source="local"),), needs={"count": 1, "plans": 0, "missions": [], "missions_readable": True,
                                                         "truncated": False, "memory_candidates": 0, "repairs": [repair]})
    assert "CASA_ABS cannot read /podcasts" in page
    assert 'href="/console?repair=CASA_ABS&amp;path=%2Fpodcasts">Mount the share root' in page
    assert "Nothing needs you." not in page
    template = (Path(__file__).resolve().parent.parent / "templates" / "console.html").read_text()
    assert "{{ ask or '' }}</textarea>" in template


# ── lessons by kind ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_mission_about_stale_nfs_is_about_the_nfs_kind():
    assert kr.kinds_in("souyldsync keeps having problems with the yt-series NFS mount") == ["nfs_mount"]
    assert kr.kinds_in("Stale file handle on /podcasts") == ["nfs_mount"] and kr.kinds_in("update radarr") == []


def test_the_lesson_is_proposed_once_as_a_candidate_and_left_alone_once_decided(tmp_path):
    from planet_express.memory import schema, store as memory_store
    if not schema.fts5_available():
        pytest.skip("no FTS5")
    store = Store(tmp_path / "db.sqlite", clock=lambda: NOW)
    store.init()
    with store._connect() as conn:
        schema.init_schema(conn)
    when = datetime(2026, 12, 15, tzinfo=UTC)
    assert kr.propose_lesson(store, now=when) == "created"
    assert kr.propose_lesson(store, now=when) == "unchanged"
    with store._connect() as conn:
        card = memory_store.get_card(conn, kr.LESSON_ID)
        assert card.status == "candidate" and card.scope == ["incident:nfs_mount"]
        memory_store.confirm(conn, kr.LESSON_ID, "operator:alice", now=when)
    assert kr.propose_lesson(store, now=when) == "kept"


def test_a_missions_recall_asks_for_its_incident_kind_too(tmp_path, monkeypatch):
    from planet_express.missions import supervisor
    store = Store(tmp_path / "db.sqlite", clock=lambda: NOW)
    store.init()
    store.reconcile_incidents("b" * 64, "t", [_observation("nfs_mount", "CASA_ABS:/podcasts", "failing", "HIGH", "x").as_dict()])
    (incident,) = store.list_incidents()
    asked = []
    monkeypatch.setattr(supervisor, "retrieve", lambda conn, tags, goal: asked.append(tags) or SimpleNamespace(cards=[]))
    grant = SimpleNamespace(scope=SimpleNamespace(stacks=["audiobookshelf"], services=[]))
    mission = SimpleNamespace(grant=lambda: grant, goal="Why is CASA_ABS failing?", incident_id=incident["id"])
    supervisor.default_memory_cards(store, mission)
    assert asked[-1] == ["stack:audiobookshelf", "incident:nfs_mount"]
    supervisor.default_memory_cards(store, SimpleNamespace(grant=lambda: grant, goal="stale file handle again",
                                                           incident_id=None))
    assert asked[-1] == ["stack:audiobookshelf", "incident:nfs_mount"]


# ── /code-review high and Codex, 5.2 ────────────────────────────────────────────────────────────────────────────────────────
def test_a_cooldown_is_said_once_an_hour_though_its_minutes_change():
    commands = Commands("refused", "cooling down: last attempt 3m ago, cooldown 30m")
    r, store, notifier = repairer(commands)
    r.run_once()
    commands.reason = "cooling down: last attempt 8m ago, cooldown 30m"
    r.run_once()
    assert len(store.events) == 1 and len(notifier.sent) == 1
    assert "PE did not restart it" in notifier.sent[0]                     # a refusal is not "the restart did not fix it"


def test_a_container_whose_folders_read_again_leaves_needs_you():
    commands = Commands("failed", "CASA_ABS still cannot read /podcasts")
    r, store, _n = repairer(commands)
    r.run_once()
    assert [i["container"] for i in kr.failed_repairs(store, now=NOW)] == ["CASA_ABS"]
    r._probe = probe_rows(("CASA_ABS", "/books", "ok"), ("CASA_ABS", "/podcasts", "timeout"))
    r.run_once()
    assert [i["container"] for i in kr.failed_repairs(store, now=NOW)] == ["CASA_ABS"]   # its own folder does not read yet
    r._probe = probe_rows(("CASA_ABS", "/podcasts", "ok"))
    r.run_once()
    assert kr.failed_repairs(store, now=NOW) == [] and store.events[-1]["payload"]["outcome"] == "recovered"
    assert len(commands.runs) == 1                                         # recovered is said, not another restart


def test_with_probe_minutes_zero_the_full_scans_rows_are_repaired_once_each(tmp_path, monkeypatch):
    from planet_express.core.state_models import MonitorSnapshot
    path = tmp_path / "monitor.json"
    monkeypatch.setattr(config, "STATE_MONITOR", path)
    snapshot = MonitorSnapshot.model_validate({"timestamp": "2026-12-15T21:00:00", "mode": "full", "nfs_mount_health": [
        {"container": "CASA_ABS", "path": "/podcasts", "status": "stale", "alert": "HIGH"}]})
    path.write_text(snapshot.model_dump_json())
    r, _store, _n = repairer()
    stamp, rows = r.scan_rows()
    assert [row.container for row in rows] == ["CASA_ABS"] and r.run_once(rows) == {"CASA_ABS": "passed"}
    r._last_scan = stamp
    assert r.scan_rows() is None                                                         # the same scan is used once


def test_a_scan_seen_while_the_host_is_busy_is_kept_for_the_next_tick(tmp_path, monkeypatch):
    from planet_express.core.state_models import MonitorSnapshot
    path = tmp_path / "monitor.json"
    monkeypatch.setattr(config, "STATE_MONITOR", path)
    path.write_text(MonitorSnapshot.model_validate({"timestamp": "t1", "mode": "full", "nfs_mount_health": []}).model_dump_json())
    r, _store, _n = repairer(state=State("running"))
    assert r.busy() and r.scan_rows() is not None and r.scan_rows() is not None     # nothing consumed it


def test_a_repair_checks_resolves_and_reports_the_same_twenty_folders():
    many = tuple(("CASA_X", f"/m{i:02d}", "stale") for i in range(25))
    commands = Commands()
    r, store, _n = repairer(commands, rows=many)
    r.run_once()
    assert len(commands.runs[0][0][2]) == 20 and len(store.resolved[0][1]) == 20


def test_only_a_stale_folder_gets_the_known_repair_line():
    assert kr.applies({"kind": "nfs_mount", "details": {"status": "stale"}})
    assert not kr.applies({"kind": "nfs_mount", "details": {"status": "timeout"}})
    assert not kr.applies({"kind": "backup_job", "details": {}})


def test_a_failed_repair_hides_only_the_folders_it_tried():
    repairs = [{"container": "CASA_X", "paths": ["/a"]}]
    incidents = [{"kind": "nfs_mount", "resource": f"CASA_X:{p}", "severity": "HIGH", "status": "open",
                  "summary": f"stat: can't stat '{p}': x"} for p in ("/a", "/b")]
    from planet_express.web import dashboard_data as dd
    items = dd.summarize_faults({"stack_tiles": [], "traefik": {"available": False}}, [], incidents=incidents, now=NOW,
                                repairs=repairs)
    assert [i["title"] for i in items] == ["CASA_X cannot read /b"]


def test_the_console_link_carries_names_only_and_the_words_are_written_by_pe():
    assert kr.fix_the_cause_href("CASA_ABS", ["/podcasts", "/../etc", "/a; rm -rf /"]) == "/console?repair=CASA_ABS&path=%2Fpodcasts"
    assert kr.fix_the_cause_href("bad name; x", ["/a"]) is None
    source = (Path(__file__).resolve().parent.parent / "planet_express" / "web" / "scruffy.py").read_text()
    assert 'request.args.get("ask"' not in source and "known_repairs.fix_the_cause_brief(container" in source


def test_the_lock_owner_is_said_in_words():
    from planet_express.agents.farnsworth import owner_words
    assert owner_words("repair:nfs:CASA_ABS") == "an NFS repair of CASA_ABS"


def test_a_folder_that_times_out_stops_the_check_at_once(tmp_path, monkeypatch):
    svc = Svc(tmp_path)
    calls = []
    monkeypatch.setattr(engine.bender, "run_argv", lambda argv, timeout: calls.append(argv) or (124, "", ""))
    monkeypatch.setattr(engine, "NFS_CHECK_RETRY_SECONDS", 0)
    ex = execution(svc)
    result = engine.RunbookEngine(svc).run(ex, runbook(container_step("check.nfs_path", {"paths": ["/a", "/b"]})),
                                           origin="repair")
    assert result.status == "failed" and len(calls) == 1


def test_the_incident_page_shows_the_fix_for_the_link_pe_writes():
    script = (Path(__file__).resolve().parent.parent / "static" / "incidents.js").read_text()
    assert 'hint.fix_href.indexOf("/console?repair=") === 0' in script
    assert kr.fix_the_cause_href("CASA_ABS", ["/podcasts"]).startswith("/console?repair=")
