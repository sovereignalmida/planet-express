"""5.4.2: the Console can set up a new stack, and knows when its check failed (docs/designs/v5.4.2-console-new-stacks.md).

Live 2026-12-19 (Journiv): every container came up healthy, PE still said the run failed (its HTTPS check could not verify the LAN CA
on this host), the reason was thrown away, the agent was never told, and the new stack could not be a plan's scope.
"""
import http.client
import json
import os
import socket
import ssl
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from checkpoint_fakes import make_env

from planet_express.application.record import removed_stacks_text
from planet_express.console import execution as ex_mod, plan as plan_mod
from planet_express.console.runtime import MAX_SEEN_CHARS, SEEN_HEADER, ConsoleRuntime
from planet_express.missions.canonical import sha256_hex
from planet_express.missions.checkpoint import CheckpointScope
from planet_express.missions.checkpoint.provider import (
    RecreateResult,
    default_project_name,
)
from planet_express.missions.checkpoint.service import UNDONE_STACKS, ScopeRefused
from planet_express.missions.grants import (
    Inventory,
    SiteLimits,
    new_stack_problems,
    validate_grant,
)
from planet_express.missions.models import Grant, GrantScope
from planet_express.missions.store import grant_resources, stack_lease_paths
from planet_express.missions.verify import checks
from planet_express.missions.verify.checks import (
    Availability,
    CheckEnv,
    HttpParams,
    availability,
    check_http,
    failure_reason,
    lan_https_host,
    tls_trust_problem,
)

KEY_USAGE = "CA cert does not include key usage extension"
REAL_PROBE = checks._tls_probe_once        # taken at import: conftest stubs it for every test


def cert_error(message=KEY_USAGE, code=1):
    exc = ssl.SSLCertVerificationError(1, f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: {message}")
    exc.verify_message, exc.verify_code, exc.reason = message, code, "CERTIFICATE_VERIFY_FAILED"
    return exc


# ── 4.2 every failed check says why ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("exc, expected", [
    (cert_error(), f"SSLCertVerificationError: {KEY_USAGE}"),
    (ConnectionRefusedError(111, "Connection refused"), "ConnectionRefusedError: Connection refused"),
    (TimeoutError("timed out"), "TimeoutError: timed out"),
    (http.client.BadStatusLine("GARBAGE FROM THE FAR SIDE"), "BadStatusLine: the reply was not valid HTTP"),
])
def test_a_failed_connection_says_why_in_words(exc, expected):
    env = CheckEnv(http=lambda req: (_ for _ in ()).throw(exc), sleep=lambda s: None)
    out = check_http(HttpParams(url="https://journal.example.lan/", consecutive=1), env, 5)
    assert not out.ok and out.detail == f"probe 1/1: connection failed ({expected})"
    assert "GARBAGE" not in out.detail                      # what the far side sent is never copied


def test_a_reason_is_one_line_redacted_and_bounded():
    why = failure_reason(ValueError("token=abcdef0123456789abcdef0123456789\n" + "x" * 400))
    assert "\n" not in why and len(why) <= checks.REASON_MAX and "abcdef0123456789abcdef" not in why


def test_file_and_probe_failures_carry_their_reason(tmp_path):
    out = checks.check_file_state(checks.FileStateParams(path=str(tmp_path / "missing"), mode="0644"), CheckEnv(), 5)
    assert not out.ok and "No such file or directory" in out.detail
    env = CheckEnv(run=lambda argv, t, m: (124, "", "", False), exec_allowlist=frozenset({"curl"}))
    out = checks.check_exec_probe(checks.ExecProbeParams(container="c", argv=["curl", "-f", "http://x/"]), env, 5)
    assert out.detail == "probe exited 124: it probably timed out"


# ── 4.1 a check that cannot pass here is refused at plan time ────────────────────────────────────

def test_the_probe_is_cached_for_ten_minutes():
    calls, clock = [], [1000.0]

    def probe(domain):
        calls.append(domain)
        return KEY_USAGE
    assert tls_trust_problem("example.lan", now=lambda: clock[0], probe=probe) == KEY_USAGE
    clock[0] += 599
    assert tls_trust_problem("example.lan", now=lambda: clock[0], probe=probe) == KEY_USAGE
    assert calls == ["example.lan"]
    clock[0] += 2
    tls_trust_problem("example.lan", now=lambda: clock[0], probe=probe)
    assert calls == ["example.lan", "example.lan"]
    assert tls_trust_problem("", probe=probe) is None


class _Sock:
    def close(self):
        pass


def _probe_with(monkeypatch, *, connect=None, wrap=None):
    monkeypatch.setattr(socket, "create_connection", connect or (lambda addr, timeout: _Sock()))

    class Done:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Ctx:
        def wrap_socket(self, sock, server_hostname):
            assert server_hostname == "pe-probe.example.lan"
            if wrap is not None:
                raise wrap
            return Done()
    monkeypatch.setattr(ssl, "create_default_context", lambda: Ctx())


@pytest.mark.parametrize("wrap, expected", [
    (None, None),                                               # trusted
    (cert_error(), KEY_USAGE),
    (cert_error("self-signed certificate in certificate chain"), "self-signed certificate in certificate chain"),
    (cert_error("Hostname mismatch", code=62), None),          # the proxy's default certificate is not the LAN wildcard
    (ssl.SSLError(1, "wrong version number"), None),          # not about trust
])
def test_the_probe_reports_only_trust_failures(monkeypatch, wrap, expected):
    _probe_with(monkeypatch, wrap=wrap)
    monkeypatch.setattr(checks, "_served_cert_covers", lambda domain: True)
    assert REAL_PROBE("example.lan") == expected


def test_a_default_certificate_for_another_name_says_nothing(monkeypatch):
    """Traefik serves its own self-signed default for a name no router has: that is not the LAN wildcard failing."""
    _probe_with(monkeypatch, wrap=cert_error("self-signed certificate", code=18))
    monkeypatch.setattr(checks, "_served_cert_covers", lambda domain: False)
    assert REAL_PROBE("example.lan") is None


def test_a_page_never_waits_on_the_probe():
    import threading
    gate, done = threading.Event(), threading.Event()

    def slow(domain):
        gate.wait(5)
        done.set()
        return KEY_USAGE
    assert tls_trust_problem("slow.lan", probe=slow, wait=False) is None       # nothing known yet: the page goes on
    gate.set()
    assert done.wait(5)
    for _ in range(50):
        if tls_trust_problem("slow.lan", probe=slow, wait=False) == KEY_USAGE:
            break
        __import__("time").sleep(0.02)
    assert tls_trust_problem("slow.lan", probe=slow, wait=False) == KEY_USAGE


def test_no_listener_says_nothing(monkeypatch):
    _probe_with(monkeypatch, connect=lambda addr, timeout: (_ for _ in ()).throw(ConnectionRefusedError(111, "refused")))
    assert REAL_PROBE("example.lan") is None


def test_an_https_lan_check_is_refused_while_the_host_cannot_verify_it():
    av = Availability(lan_domain="example.lan", tls_untrusted=KEY_USAGE)
    why = av.problem("http", {"url": "https://journal.example.lan/"})
    assert why and KEY_USAGE in why and "journal" not in why       # never echoes the agent's URL
    assert av.problem("http", {"url": "http://192.0.2.10:8000/"}) is None
    assert av.problem("http", {"url": "https://example.org/"}) is None
    assert Availability(lan_domain="example.lan").problem("http", {"url": "https://journal.example.lan/"}) is None
    assert lan_https_host("https://JOURNAL.Example.LAN./x", "example.lan")
    assert not lan_https_host("https://example.lan.evil.org/", "example.lan")


def _plan(url):
    return {"known": ["k"], "unsure": [], "options": [{
        "name": "Add it", "recommended": True, "summary": "s", "changes": ["c"], "will_not_touch": [], "effort": "small",
        "risk": {"level": "low", "text": "r"}, "rolls_back_to": "nothing", "scope": {"stacks": [], "services": [], "new_stacks": ["journiv"]},
        "checks": [{"id": "journiv-lan-https", "check": "http", "params": {"url": url}}]}]}


def test_the_plan_is_refused_before_confirm_and_plan_format_says_why():
    av = Availability(lan_domain="example.lan", tls_untrusted=KEY_USAGE)
    with pytest.raises(plan_mod.PlanError) as refused:
        plan_mod.parse(_plan("https://journal.example.lan/"), available=av)
    assert KEY_USAGE in str(refused.value)
    plan_mod.parse(_plan("http://192.0.2.10:8000/"), available=av)
    plan_mod.parse(_plan("https://journal.example.lan/"), available=Availability(lan_domain="example.lan"))
    text = plan_mod.instructions(av)
    assert "HTTPS checks of *.example.lan cannot verify on this host: " + KEY_USAGE in text
    assert "cannot verify" not in plan_mod.instructions(Availability(lan_domain="example.lan"))


def test_availability_runs_the_probe_only_with_a_lan_domain():
    seen = []
    av = availability(CheckEnv(lan_domain="example.lan", tls_probe=lambda d: seen.append(d) or KEY_USAGE))
    assert av.tls_untrusted == KEY_USAGE and seen == ["example.lan"]
    assert availability(CheckEnv(tls_probe=lambda d: pytest.fail("no domain, no probe"))).tls_untrusted is None
    assert availability(CheckEnv(lan_domain="example.lan", tls_probe=lambda d: 1 / 0)).tls_untrusted is None


def test_hull_diagnostics_names_it_with_the_fix(monkeypatch):
    import time

    from planet_express.core import config
    from planet_express.web import dashboard_data
    monkeypatch.setattr(checks, "_tls_cache", {config.LAN_ONLY_DOMAIN: (time.monotonic(), KEY_USAGE)})
    monkeypatch.setattr(dashboard_data, "load_findings", lambda: None)
    found = dashboard_data.summarize_findings()
    assert found["available"] and found["counts"]["high"] == 1
    desc = found["top"][0]["description"]
    assert desc.startswith("PE cannot verify the LAN certificate: " + KEY_USAGE) and "keyCertSign, cRLSign" in desc
    monkeypatch.setattr(checks, "_tls_probe_once", lambda d: None)
    monkeypatch.setattr(checks, "_tls_cache", {})
    assert dashboard_data.lan_tls_finding() is None


# ── 4.3 the thread line names the failed checks ──────────────────────────────────────────────────

def _view(n_failed, total=7):
    rows = [{"id": f"c{i}", "state": "fail", "label": f"https://h{i}.example.lan/ answers",
             "evidence": f"probe 1/1: connection failed (SSLCertVerificationError: {KEY_USAGE})"} for i in range(n_failed)]
    rows += [{"id": f"ok{i}", "state": "pass", "label": f"ok {i}", "evidence": "ok"} for i in range(total - n_failed)]
    return {"headline": f"{n_failed} of {total} failed: {rows[0]['label']}", "checks": rows}


def test_thread_line_lists_one_three_and_five_failed_checks():
    one = ex_mod.verdict_with_reasons(_view(1))
    assert one == f"1 of 7 failed: https://h0.example.lan/ answers (probe 1/1: connection failed (SSLCertVerificationError: {KEY_USAGE}))"
    three = ex_mod.verdict_with_reasons(_view(3))
    assert three.count("SSLCertVerificationError") == 3 and "more" not in three
    five = ex_mod.verdict_with_reasons(_view(5))
    assert five.count("SSLCertVerificationError") == 3 and five.endswith("+2 more, in the run above")
    assert ex_mod.verdict_with_reasons({"headline": "All 3 checks passed.", "checks": []}) == "All 3 checks passed"


# ── 4.4 the agent's next turn starts from what PE saw ────────────────────────────────────────────

def _msg(seq, role, text):
    return SimpleNamespace(seq=seq, role=role, text=text, at=seq * 10)


class _Console:
    def __init__(self, msgs, runs=()):
        self.msgs, self.runs = msgs, list(runs)

    def recent_messages(self, conv_id, limit=200):
        return self.msgs

    def executions(self, conv_id):
        return self.runs


def _runtime(console, view=None, monkeypatch=None):
    rt = ConsoleRuntime.__new__(ConsoleRuntime)
    rt.console = console
    rt.missions = SimpleNamespace(get_mission=lambda mid: SimpleNamespace(id=mid, updated_at=1000))
    if monkeypatch is not None:
        monkeypatch.setattr(ex_mod, "verification_view", lambda mission: view)
    return rt


def test_a_first_turn_has_no_block():
    rt = _runtime(_Console([_msg(1, "operator", "set up journiv")]))
    assert rt._seen_block("c", 1) == ""


def test_after_a_failed_run_the_block_carries_pes_lines_and_the_exact_reasons(monkeypatch):
    msgs = [_msg(1, "operator", "set up journiv"), _msg(2, "agent", "Here is a plan."),
            _msg(3, "system", "Authorised by chris: option A (Add it)."),
            _msg(4, "system", "The plan has been carried out. PE is checking it worked."),
            _msg(5, "system", "PE's checks did not pass. 1 of 7 failed: …"),
            _msg(6, "operator", "Keep working on it:")]
    rt = _runtime(_Console(msgs, runs=[{"id": 1, "mission_id": "M-54", "status": "ended"}, {"id": 2, "mission_id": "M-55", "status": "withdrawn"}]), _view(1), monkeypatch)
    block = rt._seen_block("c", 6)
    assert block.startswith(SEEN_HEADER + "\n- Authorised by chris")
    assert "Keep working on it" not in block and "Here is a plan" not in block          # never the operator's or the agent's words
    assert f"- c0 (https://h0.example.lan/ answers): probe 1/1: connection failed (SSLCertVerificationError: {KEY_USAGE})" in block
    assert "- PE's checks failed: 1 of 7." in block


def test_after_a_clean_run_the_block_has_no_failed_checks(monkeypatch):
    msgs = [_msg(2, "agent", "plan"), _msg(3, "system", "Done and verified by PE: all 2 checks passed."), _msg(4, "operator", "thanks")]
    block = _runtime(_Console(msgs, runs=[{"id": 1, "mission_id": "M-1", "status": "ended"}]), {"checks": [{"state": "pass"}]}, monkeypatch)._seen_block("c", 4)
    assert block == SEEN_HEADER + "\n- Done and verified by PE: all 2 checks passed."


def test_the_block_is_bounded_keeping_the_newest_lines():
    msgs = [_msg(1, "agent", "x")] + [_msg(i, "system", f"line {i} " + "y" * 300) for i in range(2, 60)] + [_msg(99, "operator", "go")]
    block = _runtime(_Console(msgs))._seen_block("c", 99)
    assert len(block) <= MAX_SEEN_CHARS and block.startswith(SEEN_HEADER) and "line 59 " in block and "line 2 " not in block


def test_the_block_is_redacted():
    msgs = [_msg(1, "agent", "x"), _msg(2, "system", "password=hunter2hunter2hunter2"), _msg(3, "operator", "go")]
    assert "hunter2hunter2" not in _runtime(_Console(msgs))._seen_block("c", 3)


# ── 4.5 a plan may create a new stack ────────────────────────────────────────────────────────────

INV = SimpleNamespace(stacks=("media", "network"), services=("media/web",))


def test_new_stacks_parse_and_refusals():
    plan = plan_mod.parse(_plan("http://192.0.2.10:8000/"), inventory=INV)
    assert plan.options[0].scope.new_stacks == ["journiv"]
    bad = _plan("http://192.0.2.10:8000/")
    bad["options"][0]["scope"]["new_stacks"] = ["media"]
    with pytest.raises(plan_mod.PlanError, match="already a stack on this host"):
        plan_mod.parse(bad, inventory=INV)
    for names in (["../x"], ["a", "b", "c", "d", "e"], ["a", "a"]):
        bad["options"][0]["scope"]["new_stacks"] = names
        with pytest.raises(plan_mod.PlanError):
            plan_mod.parse(bad, inventory=INV)
    bad["options"][0]["scope"] = {"stacks": ["media"], "services": [], "new_stacks": ["media"]}
    with pytest.raises(plan_mod.PlanError):
        plan_mod.parse(bad, inventory=INV)


def test_a_plan_and_a_grant_without_new_stacks_keep_their_hash():
    doc = _plan("http://192.0.2.10:8000/")
    doc["options"][0]["scope"] = {"stacks": ["media"], "services": []}
    canon = plan_mod.canonical(plan_mod.parse(doc))
    assert "new_stacks" not in canon["options"][0]["scope"]
    grant = Grant(tier="repair", scope=GrantScope(stacks=["media"]))
    dumped = grant.model_dump(mode="json")
    assert "new_stacks" not in dumped["scope"] and "files" not in dumped["scope"]
    # golden: the v5.4.1 form of this grant, hashed as it always was
    assert grant.hash() == sha256_hex({"v": 1, "tier": "repair", "scope": {"stacks": ["media"], "services": [], "hosts": ["local"]},
                                       "window": {"deny": [], "allow": None}, "credentials": [],
                                       "budgets": {"wall_s": 1800, "tool_calls": 200, "output_bytes": 4194304, "retries": 2},
                                       "on_verify_fail": "needs_operator",
                                       "verification": {"checks": [], "agreed_at": 0, "plan_sha256": None}})
    assert "new_stacks" in Grant(tier="repair", scope=GrantScope(new_stacks=["journiv"])).model_dump(mode="json")["scope"]
    with pytest.raises(ValueError):
        GrantScope(stacks=["journiv"], new_stacks=["journiv"])


def test_a_new_stack_is_leased_with_its_folder(tmp_path):
    grant = Grant(tier="repair", scope=GrantScope(new_stacks=["journiv"]))
    assert grant_resources(grant) == ["host:local/stack:journiv"]
    paths = stack_lease_paths(grant, str(tmp_path))
    assert f"host:local/path:{tmp_path}/journiv" in paths["host:local/stack:journiv"]


def test_validate_grant_checks_the_folder(tmp_path):
    inv = Inventory(hosts=("local",), stacks=("media",), services=())
    grant = Grant(tier="repair", scope=GrantScope(new_stacks=["journiv"]))
    problems = validate_grant(grant, inventory=inv, known_checks=set(), known_tools=set(),
                              limits=SiteLimits(10**6, 10**6, 2**40, 100), stacks_root=str(tmp_path))
    assert not any("journiv" in p for p in problems)
    (tmp_path / "journiv").mkdir()
    assert new_stack_problems(["journiv"], str(tmp_path)) == []                      # an empty folder is fine
    (tmp_path / "journiv" / "docker-compose.yml").write_text("services: {}\n")
    assert "is not empty" in new_stack_problems(["journiv"], str(tmp_path))[0]
    os.symlink(tmp_path / "journiv", tmp_path / "linked")
    assert "not a folder" in new_stack_problems(["linked"], str(tmp_path))[0]
    taken = Grant(tier="repair", scope=GrantScope(new_stacks=["media"]))
    problems = validate_grant(taken, inventory=inv, known_checks=set(), known_tools=set(),
                              limits=SiteLimits(10**6, 10**6, 2**40, 100), stacks_root=str(tmp_path))
    assert any("already a stack on this host" in p for p in problems)
    assert new_stack_problems(["x"], None)


# ── checkpoint and Undo ──────────────────────────────────────────────────────────────────────────

def _env(tmp_path, down_ok=True):
    env = make_env(tmp_path)
    env.downs = []
    real = env.docker

    env.workdirs = None                                         # None: the stack's own folder

    def run(argv, timeout):
        if argv[:3] == ["docker", "ps", "-a"] and "--format" in argv:
            dirs = env.workdirs if env.workdirs is not None else [str(env.stacks / "journiv")]
            return 0, "\n".join(dirs), ""
        if "down" in argv:
            assert "-v" not in argv and "--volumes" not in argv, "Undo never deletes volumes"
            env.downs.append(list(argv))
            return (0, "", "") if down_ok else (1, "", "Error response from daemon: boom")
        return real(argv, timeout)
    env.provider.run = run
    return env


def _create_stack(env, name="journiv"):
    folder = env.stacks / name
    (folder / "data").mkdir(parents=True)
    (folder / "docker-compose.yml").write_text("services:\n  app:\n    image: example/journiv\n")
    (folder / ".env").write_text("SECRET_KEY=keep-me\n")
    (folder / "data" / "db.sqlite").write_bytes(b"data")
    return folder


def test_a_run_that_created_a_stack_is_undone_by_taking_it_down_and_moving_its_folder(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    manifest = env.svc.manifest(cid)
    assert manifest["created"] == [{"stack": "journiv", "path": str(env.stacks / "journiv"), "project": "journiv"}]
    folder = _create_stack(env)                                          # what the session did
    env.svc.capture_post(cid)
    report = env.svc.restore(cid)
    assert report.ok and report.removed_stacks == [{"stack": "journiv", "kept_at": str(env.stacks / UNDONE_STACKS / f"{cid}-journiv")}]
    assert env.downs and env.downs[0][env.downs[0].index("-p") + 1] == "journiv" and env.downs[0][-2:] == ["down", "--remove-orphans"]
    assert not folder.exists()
    kept = env.stacks / UNDONE_STACKS / f"{cid}-journiv"
    assert (kept / ".env").read_text() == "SECRET_KEY=keep-me\n" and (kept / "data" / "db.sqlite").read_bytes() == b"data"
    done = [json.loads(e.body_json) for e in env.ms.events(env.mission.id) if json.loads(e.body_json).get("event") == "checkpoint.restore_done"]
    assert done[-1]["removed_stacks"][0]["stack"] == "journiv"
    assert "journiv" not in __import__("planet_express.missions.assembly", fromlist=["x"]).discover_inventory(str(env.stacks)).stacks


def test_the_moved_folder_is_not_counted_against_the_checkpoint_store(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    folder = _create_stack(env)
    (folder / "data" / "big.bin").write_bytes(b"x" * 200_000)
    before = env.svc.store.total_bytes()
    env.svc.capture_post(cid)
    env.svc.restore(cid)
    assert env.svc.store.total_bytes() - before < 100_000


def test_a_stack_folder_already_there_and_not_empty_refuses_the_run(tmp_path):
    env = _env(tmp_path)
    _create_stack(env)
    with pytest.raises(ScopeRefused, match="not empty"):
        env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))


def test_a_folder_replaced_since_the_run_is_left_alone(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    folder = _create_stack(env)
    env.svc.capture_post(cid)
    os.rename(folder, env.stacks / "journiv-moved")
    _create_stack(env)                                                     # a different folder by the same name
    report = env.svc.restore(cid)
    assert report.ok and not report.removed_stacks and not env.downs
    assert any("not the one this run left" in i["note"] for i in report.left_alone)
    assert (env.stacks / "journiv").exists()


def test_a_run_that_never_created_its_stack_needs_nothing(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    env.svc.capture_post(cid)
    report = env.svc.restore(cid)
    assert report.ok and not report.removed_stacks and not env.downs and not report.left_alone


def test_a_failed_down_leaves_the_folder_and_says_so(tmp_path):
    env = _env(tmp_path, down_ok=False)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    folder = _create_stack(env)
    env.svc.capture_post(cid)
    report = env.svc.restore(cid)
    assert not report.ok and folder.exists() and "compose down did not run" in report.unrestored[0]["reason"]


def test_undo_takes_down_only_the_recorded_project_never_one_the_run_named(tmp_path):
    env = _env(tmp_path)
    _create_stack(env)
    assert env.provider.down_project("journiv", "journiv") == RecreateResult(True, ("project:journiv",))
    assert env.downs[-1][env.downs[-1].index("-p") + 1] == "journiv" and "-f" in env.downs[-1]
    env.docker.projects["journiv"] = "media"                 # the run copied another stack's compose, `name: media` and all
    refused = env.provider.down_project("journiv", "journiv")
    assert not refused.ok and "'media'" in refused.error and len(env.downs) == 1
    assert default_project_name("My.Stack_1") == "mystack_1"


def test_a_new_stacks_compose_changed_since_the_run_is_drift(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    folder = _create_stack(env)
    env.svc.capture_post(cid)
    (folder / "docker-compose.yml").write_text("services:\n  app:\n    image: example/journiv:2\n")    # someone edited it since
    report = env.svc.restore(cid)
    assert report.status == "refused" and not env.downs and folder.exists()
    assert env.svc.restore(cid, ack_drift=True, actor="operator:chris").removed_stacks


def test_a_recapture_keeps_what_the_run_created(tmp_path):
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    env.svc.capture_post(cid)                                  # the run ended without creating it
    _create_stack(env)                                         # the operator sets it up by hand afterwards
    env.svc.capture_post(cid)                                  # a non-undo rollback takes the snapshot again
    report = env.svc.restore(cid)
    assert not env.downs and (env.stacks / "journiv").exists() and any("not the one" in i["note"] for i in report.left_alone)


def test_an_operators_empty_folder_stays_and_only_its_content_moves(tmp_path):
    env = _env(tmp_path)
    (env.stacks / "journiv").mkdir()
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    assert "pre_existing" in env.svc.manifest(cid)["created"][0]
    _create_stack(env)
    env.svc.capture_post(cid)
    report = env.svc.restore(cid)
    assert report.ok and (env.stacks / "journiv").is_dir() and not os.listdir(env.stacks / "journiv")
    assert (env.stacks / UNDONE_STACKS / f"{cid}-journiv" / ".env").exists()


def test_an_untouched_empty_folder_needs_nothing(tmp_path):
    env = _env(tmp_path)
    (env.stacks / "journiv").mkdir()
    cid = env.svc.create(env.mission.id, CheckpointScope(new_stacks=("journiv",)))
    env.svc.capture_post(cid)
    report = env.svc.restore(cid)
    assert report.ok and not env.downs and not report.removed_stacks and (env.stacks / "journiv").is_dir()


def test_a_run_that_created_a_stack_is_never_nothing_changed(tmp_path):
    from planet_express.missions import recovery
    env = _env(tmp_path)
    cid = env.svc.create(env.mission.id, CheckpointScope(stacks=("media",), new_stacks=("journiv",)))
    _create_stack(env)
    env.svc.capture_post(cid)
    post = [json.loads(e.body_json) for e in env.ms.events(env.mission.id) if json.loads(e.body_json).get("event") == "checkpoint.post_captured"]
    assert post[-1]["changed"] == [] and post[-1]["created"] == ["journiv"]
    manifest = env.svc.manifest(cid)
    assert not recovery.matches_checkpoint(recovery.collect_host_state(env.svc, manifest), manifest)


def test_removed_stacks_text_for_the_record():
    assert removed_stacks_text(["journiv"]) == "Undo removed the new stack journiv (its folder is kept beside the stacks, in .pe-undone)"
    assert removed_stacks_text(["a", "b"]).startswith("Undo removed the new stacks a, b (their folders")


def test_a_new_stack_sharing_another_stacks_project_name_is_refused(tmp_path):
    (tmp_path / "media").mkdir()
    assert "already another stack's" in new_stack_problems(["Media"], str(tmp_path))[0]
    assert "already another stack's" in new_stack_problems(["a.b", "ab"], str(tmp_path))[0]
    assert new_stack_problems(["journiv"], str(tmp_path)) == []


def test_undo_refuses_a_project_with_containers_from_another_folder(tmp_path):
    env = _env(tmp_path)
    _create_stack(env)
    env.workdirs = [str(env.stacks / "journiv"), str(env.stacks / "media")]
    refused = env.provider.down_project("journiv", "journiv")
    assert not refused.ok and "started from" in refused.error and not env.downs


def test_telegram_confirm_card_names_the_new_stack():
    from planet_express.console.telegram import ConsoleTelegram
    view = {"needs_elevation": False, "scope": {"stacks": [], "services": [], "new_stacks": ["journiv"]}, "option": "Add it",
            "fingerprint": "abcd1234", "summary": "s", "warnings": [], "access": "full", "will_not_touch": [],
            "limits": {"minutes": 30, "steps": 200}, "checks": [], "on_verify_fail": "needs_operator"}
    card = ConsoleTelegram._card(SimpleNamespace(), SimpleNamespace(id="c" * 16), "A", view, "chris")
    assert "scope: journiv (new stack: Undo takes it down)" in card
