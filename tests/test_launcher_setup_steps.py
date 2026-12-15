"""The launcher's setup steps (contract 22.5): probe, repair, undo and journal, on a throwaway tree."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from launcher_support import load_helper

from planet_express.missions.launcher.config import CONF_PATH, LaunchConf, mos_conf_path
from planet_express.missions.launcher.setup_steps import (
    LauncherSudoers,
    MemoryJournal,
    Paths,
    StepError,
    StepRefused,
    launcher_steps,
    probe_all,
    repair_all,
    undo_all,
)
from planet_express.setup.journal import Journal

ME, MY_GID = os.geteuid(), os.getegid()


def paths(tmp_path, **over):
    tmp_path.chmod(0o755)
    base = {"core_uid": ME, "core_gid": MY_GID, "core_user": "pe", "uid_min": 61000, "uid_max": 61009,
                "cgroup_root": str(tmp_path / "cg" / "sessions"), "workspace_root": str(tmp_path / "var" / "ws"),
                "sock_root": str(tmp_path / "run" / "socks"), "helper": str(tmp_path / "usr" / "libexec" / "pe" / "pe-launch"),
                "conf": str(tmp_path / "etc" / "pe" / "launch.conf"), "sudoers": str(tmp_path / "etc" / "sudoers.d" / "pe"),
                "unit_dropin": str(tmp_path / "etc" / "systemd" / "launcher.conf"),
                "tmpfiles_conf": str(tmp_path / "etc" / "tmpfiles.d" / "planetexpress-sessions.conf"),
                "boot_script": str(tmp_path / "data" / "launcher-boot.sh"), "interpreter": "/usr/bin/python3",
                "owner_uid": ME, "owner_gid": MY_GID, "below": str(tmp_path), "passwd": str(tmp_path / "passwd"), "check_delegation": False,
                "group": str(tmp_path / "group"), "run": visudo_ok, "sudoers_main": str(tmp_path / "etc" / "sudoers"),
                "sudoers_dir": str(tmp_path / "etc" / "sudoers.d"),
                "session_sudoers": str(tmp_path / "etc" / "sudoers.d" / "planetexpress-sessions")}
    base.update(over)
    ACLS.clear()
    DB.update(passwd=base["passwd"], group=base["group"])
    (tmp_path / "etc" / "sudoers.d").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc" / "sudoers.d").chmod(0o755)
    (tmp_path / "etc").chmod(0o755)
    (tmp_path / "etc" / "sudoers").write_text("root ALL=(ALL:ALL) ALL\n")
    (tmp_path / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\npe:x:1000:1000::/home/pe:/bin/sh\n")
    (tmp_path / "group").write_text("root:x:0:\npe:x:1000:\n")
    return Paths(**base)


ACLS: dict[tuple[str, bool], dict[str, str]] = {}          # (path, default?) -> {"user:<uid>": perms}: a fake getfacl/setfacl


def fake_acl(argv):
    default = "-d" in argv
    path = argv[-1]
    entries = ACLS.setdefault((path, default), {})
    if argv[0].endswith("getfacl"):
        return subprocess.CompletedProcess(argv, 0, "".join(f"{k}:{v}\n" for k, v in entries.items()).encode(), b"")
    if "-m" in argv:
        for spec in argv[argv.index("-m") + 1].split(","):
            if spec.startswith("m::"):
                entries["mask:"] = spec[3:]
            else:
                key, _, perms = spec.removeprefix("u:").partition(":")
                entries[f"user:{key}"] = perms
                if "mask:" in entries:                     # setfacl recalculates an existing mask, as the real one does
                    entries["mask:"] = "".join(c for c in "rwx" if any(c in v for k, v in entries.items() if k != "mask:"))
    elif "-x" in argv:
        entries.pop("user:" + argv[argv.index("-x") + 1].removeprefix("u:"), None)
    return subprocess.CompletedProcess(argv, 0, b"", b"")


DB: dict[str, str] = {}                                    # the throwaway passwd and group files the fake account tools edit


def _rows(kind):
    return [line.split(":") for line in Path(DB[kind]).read_text().splitlines() if line]


def _write(kind, rows):
    Path(DB[kind]).write_text("".join(":".join(r) + "\n" for r in rows))


def fake_accounts(argv):
    """groupadd/useradd/usermod/gpasswd/userdel/groupdel over the throwaway files, as the real tools behave for the argv
    SessionAccess runs (a `--system` group takes the next free gid from 990 down)."""
    tool, args = os.path.basename(argv[0]), argv[1:]
    groups, users = _rows("group"), _rows("passwd")
    name = args[-1]
    if tool == "groupadd":
        if any(g[0] == name for g in groups):
            return subprocess.CompletedProcess(argv, 9, b"", b"group exists")
        gid = args[args.index("--gid") + 1] if "--gid" in args else str(min([990] + [int(g[2]) - 1 for g in groups if 100 < int(g[2]) <= 990]))
        _write("group", groups + [[name, "x", gid, ""]])
    elif tool == "useradd":
        opt = dict(zip(args[:-1:2], args[1:-1:2])) if "--system" not in args else dict(zip(args[1:-1:2], args[2:-1:2]))
        no_home = [a for a in args if a != "--no-create-home"]
        opt = dict(zip(no_home[1:-1:2], no_home[2:-1:2]))
        _write("passwd", users + [[name, "x", opt["--uid"], opt["--gid"], "", opt["--home-dir"], opt["--shell"]]])
        for g in groups:
            if g[0] == opt["--groups"]:
                g[3] = ",".join([m for m in g[3].split(",") if m] + [name])
        _write("group", groups)
    elif tool in ("usermod", "gpasswd"):
        member, group = (name, args[args.index("--groups") + 1]) if tool == "usermod" else (args[1], args[2])
        for g in groups:
            if g[0] == group:
                now = [m for m in g[3].split(",") if m and m != member]
                g[3] = ",".join(now + ([member] if tool == "usermod" else []))
        _write("group", groups)
    elif tool == "userdel":
        _write("passwd", [u for u in users if u[0] != name])
        for g in groups:
            g[3] = ",".join(m for m in g[3].split(",") if m and m != name)
        _write("group", groups)
    elif tool == "groupdel":
        _write("group", [g for g in groups if g[0] != name])
    fake_accounts.calls.append(argv)
    return subprocess.CompletedProcess(argv, 0, b"", b"")


fake_accounts.calls = []
ACCOUNT_TOOLS = ("groupadd", "useradd", "usermod", "gpasswd", "userdel", "groupdel")


def visudo_ok(argv, **kw):
    if argv[0].endswith(("getfacl", "setfacl")):
        return fake_acl(argv)
    if os.path.basename(argv[0]) in ACCOUNT_TOOLS:
        return fake_accounts(argv)
    visudo_ok.calls.append(argv)
    return subprocess.CompletedProcess(argv, 0, b"", b"")


visudo_ok.calls = []


def visudo_bad(argv, **kw):
    return subprocess.CompletedProcess(argv, 1, b"", b"parse error")


def by_name(steps):
    return {s.name: s for s in steps}


# ── which steps there are ───────────────────────────────────────────────────

def test_the_steps_are_named_in_dependency_order(tmp_path):
    names = [s.name for s in launcher_steps(paths(tmp_path))]
    assert names == ["session-uid-range", "launcher-helper", "launcher-sudoers", "session-access",
                     "cgroup-tree", "workspace-root", "socket-root", "socket-root-boot"]
    # sudoers-readable is retired (trust mode removed the Repair gate it served): new plans leave it out, undo still finds it
    retired = [s.name for s in launcher_steps(paths(tmp_path), include_retired=True)]
    assert retired == [*names[:4], "sudoers-readable", *names[4:]]


def test_mos_has_no_sudoers_step(tmp_path):
    names = [s.name for s in launcher_steps(paths(tmp_path, flavour="mos"))]
    assert "launcher-sudoers" not in names and "sudoers-readable" not in names and "session-access" not in names
    assert "socket-root-boot" not in names            # no tmpfiles.d on MOS: the boot script makes sock_root
    assert "cgroup-tree" in names


# ── probe, repair, probe ────────────────────────────────────────────────────

def test_a_fresh_host_needs_every_step_and_none_is_blocked(tmp_path):
    states = probe_all(launcher_steps(paths(tmp_path)))
    assert not any(s.ok for s in states.values()) and not any(s.blocked for s in states.values())


def test_repair_makes_every_step_satisfied_and_a_second_run_changes_nothing(tmp_path):
    steps = launcher_steps(paths(tmp_path))
    journal = MemoryJournal()
    first = repair_all(steps, journal)
    assert set(first.values()) == {"repaired"}, first
    assert all(s.ok for s in probe_all(steps).values())
    again = repair_all(steps, MemoryJournal())
    assert set(again.values()) == {"already in place"}


def test_conf_helper_and_sudoers_have_the_documented_content_and_modes(tmp_path):
    p = paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    conf = Path(p.conf)
    assert conf.read_text() == p.launch_conf().render() and oct(conf.stat().st_mode & 0o777) == "0o600"
    helper = Path(p.helper)
    text = helper.read_text()
    assert text.startswith("#!/usr/bin/python3 -IS\n") and oct(helper.stat().st_mode & 0o777) == "0o755"
    source = Path(__file__).resolve().parents[1] / "planet_express/missions/launcher/pe_launch.py"
    expected = source.read_text().split("\n", 1)[1].replace(f'CONF_PATH = "{CONF_PATH}"', f'CONF_PATH = "{p.conf}"')
    assert text.split("\n", 1)[1] == expected      # only the interpreter line and (off the default) the CONF_PATH line differ
    sudoers = Path(p.sudoers).read_text()
    assert f"Defaults!{p.helper} env_reset, !setenv, !env_editor" in sudoers
    assert f'pe ALL=(root) NOPASSWD: {p.helper} ""' in sudoers
    assert oct(Path(p.sudoers).stat().st_mode & 0o777) == "0o440"
    assert [s for s in Path(p.sudoers).parent.iterdir() if s.name.startswith(".")] == []     # no staging file left


def test_the_conf_setup_writes_is_the_conf_the_helper_accepts(tmp_path):
    p = paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    conf = load_helper().load_conf(p.conf, trusted_uid=ME, below=str(tmp_path))
    assert (conf["uid_min"], conf["uid_max"], conf["core_uid"]) == (61000, 61009, ME)
    assert conf["cgroup_root"] == p.cgroup_root and conf["workspace_root"] == p.workspace_root
    assert LaunchConf.parse(Path(p.conf).read_text()) == p.launch_conf()


def test_directories_are_owned_by_core_with_the_documented_modes(tmp_path):
    p = paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    for path in (p.workspace_root, p.sock_root):
        info = os.lstat(path)
        assert oct(info.st_mode & 0o7777) == "0o711" and info.st_uid == ME


def test_the_cgroup_tree_step_is_a_delegate_dropin_on_systemd_and_a_boot_script_on_mos(tmp_path):
    p = paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    assert "Delegate=yes" in Path(p.unit_dropin).read_text()
    mos = paths(tmp_path / "mos", flavour="mos") if (tmp_path / "mos").mkdir() is None else None
    repair_all(launcher_steps(mos), MemoryJournal())
    script = Path(mos.boot_script).read_text()
    assert script.startswith("#!/bin/sh\n") and "+pids" in script and mos.cgroup_root in script
    assert oct(Path(mos.boot_script).stat().st_mode & 0o777) == "0o700"


# ── refusing to build on an unsafe host ─────────────────────────────────────

def test_a_group_writable_helper_directory_blocks_the_helper_step_and_writes_nothing(tmp_path):
    p = paths(tmp_path)
    parent = Path(p.helper).parent
    parent.mkdir(parents=True)
    parent.chmod(0o775)
    for d in parent.parents:
        if d == tmp_path:
            break
        d.chmod(0o755)
    step = by_name(launcher_steps(p))["launcher-helper"]
    state = step.probe()
    assert state.blocked and "untrusted" in state.detail
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert not Path(p.helper).exists()


def test_a_symlinked_helper_directory_blocks_the_helper_step(tmp_path):
    p = paths(tmp_path)
    real = tmp_path / "elsewhere"
    real.mkdir()
    real.chmod(0o755)
    parent = Path(p.helper).parent
    parent.parent.mkdir(parents=True)
    parent.parent.chmod(0o755)
    parent.symlink_to(real)
    state = by_name(launcher_steps(p))["launcher-helper"].probe()
    assert state.blocked and "symlink" in state.detail


def test_a_symlinked_helper_file_is_never_followed(tmp_path):
    p = paths(tmp_path)
    parent = Path(p.helper).parent
    parent.mkdir(parents=True)
    for d in (parent, parent.parent):
        d.chmod(0o755)
    (tmp_path / "victim").write_text("x")
    Path(p.helper).symlink_to(tmp_path / "victim")
    step = by_name(launcher_steps(p))["launcher-helper"]
    assert step.probe().blocked
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert (tmp_path / "victim").read_text() == "x"


def test_a_changed_helper_is_flagged_and_repaired(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    repair_all(steps, MemoryJournal())
    Path(p.helper).write_text("#!/bin/sh\necho evil\n")
    state = by_name(steps)["launcher-helper"].probe()
    assert not state.ok and not state.blocked and "differs" in state.detail
    repair_all(steps, MemoryJournal())
    assert "evil" not in Path(p.helper).read_text()


def test_a_helper_with_the_wrong_mode_is_not_satisfied(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    repair_all(steps, MemoryJournal())
    Path(p.helper).chmod(0o775)
    assert not by_name(steps)["launcher-helper"].probe().ok


def test_the_uid_range_refuses_one_that_collides_with_an_account(tmp_path):
    p = paths(tmp_path)
    Path(p.passwd).write_text("root:x:0:0::/:/bin/sh\nsvc:x:61005:61005::/:/bin/sh\n")
    state = by_name(launcher_steps(p))["session-uid-range"].probe()
    assert state.blocked and "svc" in state.detail
    Path(p.passwd).write_text("root:x:0:0::/:/bin/sh\n")
    Path(p.group).write_text("root:x:0:\nodd:x:61001:\n")
    assert "odd" in by_name(launcher_steps(p))["session-uid-range"].probe().detail


def test_an_account_outside_the_range_whose_primary_group_is_inside_it_is_a_collision(tmp_path):
    p = paths(tmp_path)
    Path(p.passwd).write_text("root:x:0:0::/:/bin/sh\nsvc:x:2000:61001::/:/bin/sh\n")
    state = by_name(launcher_steps(p))["session-uid-range"].probe()
    assert state.blocked and "svc" in state.detail


def test_an_impossible_range_is_blocked_not_written(tmp_path):
    p = paths(tmp_path, uid_min=61000, uid_max=61000)
    state = by_name(launcher_steps(p))["session-uid-range"].probe()
    assert not state.ok
    p2 = paths(tmp_path, core_uid=61005)
    assert by_name(launcher_steps(p2))["session-uid-range"].probe().blocked


def test_a_workspace_root_that_is_a_symlink_is_never_replaced(tmp_path):
    p = paths(tmp_path)
    (tmp_path / "var").mkdir()
    (tmp_path / "target").mkdir()
    Path(p.workspace_root).symlink_to(tmp_path / "target")
    step = by_name(launcher_steps(p))["workspace-root"]
    assert step.probe().blocked
    with pytest.raises(StepError):
        step.repair(MemoryJournal())


# ── sudoers ─────────────────────────────────────────────────────────────────

def test_visudo_rejecting_the_fragment_installs_nothing_and_leaves_no_staging_file(tmp_path):
    p = paths(tmp_path, run=visudo_bad)
    step = LauncherSudoers(p)
    with pytest.raises(StepError, match="visudo"):
        step.repair(MemoryJournal())
    assert list(Path(p.sudoers).parent.iterdir()) == []


def test_visudo_is_run_on_the_candidate_and_on_the_installed_file(tmp_path):
    visudo_ok.calls.clear()
    p = paths(tmp_path)
    LauncherSudoers(p).repair(MemoryJournal())
    targets = [c[-1] for c in visudo_ok.calls]
    assert any(t.endswith(".check") for t in targets) and p.sudoers in targets
    assert all(c[:3] == [p.visudo, "-c", "-f"] for c in visudo_ok.calls)


def test_the_sudoers_step_does_not_care_whether_a_legacy_sudoers_file_is_preserved(tmp_path):
    p = paths(tmp_path)
    legacy = Path(p.sudoers).parent / "casa-planetexpress"
    legacy.write_text("# the 2.0 grant, preserved\n")
    repair_all(launcher_steps(p), MemoryJournal())
    assert Path(p.sudoers).exists() and legacy.read_text() == "# the 2.0 grant, preserved\n"


def test_the_sudoers_rule_allows_the_helper_with_no_arguments_only(tmp_path):
    p = paths(tmp_path)
    text = LauncherSudoers(p).wanted().decode()
    rule = [l for l in text.splitlines() if "NOPASSWD" in l]
    assert rule == [f'pe ALL=(root) NOPASSWD: {p.helper} ""']
    assert "ALL=(ALL)" not in text and "*" not in text


# ── journal and undo ────────────────────────────────────────────────────────

def test_evidence_is_journaled_before_each_write(tmp_path):
    p = paths(tmp_path)
    journal = MemoryJournal()
    repair_all(launcher_steps(p), journal)
    kinds = [e["type"] for e in journal.events if e.get("step") == "launcher-helper"]
    assert kinds[0] == "step_started" and kinds[-1] == "step_ok" and kinds[1:-1] and set(kinds[1:-1]) == {"evidence"}
    assert journal.evidence("launcher-helper")["sha256"]


def test_undo_removes_what_setup_made_newest_first_and_only_that(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    result = undo_all(steps, journal)
    assert not any(v.startswith("REFUSED") for v in result.values()), result
    for gone in (p.conf, p.helper, p.sudoers, p.unit_dropin, p.workspace_root, p.sock_root):
        assert not os.path.lexists(gone), gone
    assert Path(p.sudoers).parent.exists() and tmp_path.exists()


def test_undo_refuses_over_a_file_changed_after_setup_wrote_it(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    Path(p.helper).write_text(Path(p.helper).read_text() + "\n# local edit\n")
    result = undo_all(steps, journal)
    assert result["launcher-helper"].startswith("REFUSED") and Path(p.helper).exists()
    assert any(e["type"] == "undo_refused" for e in journal.events)


def test_undo_restores_a_file_setup_replaced(tmp_path):
    p = paths(tmp_path)
    Path(p.conf).parent.mkdir(parents=True)
    Path(p.conf).parent.chmod(0o755)
    Path(p.conf).write_text("old conf\n")
    Path(p.conf).chmod(0o600)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    assert Path(p.conf).read_text() != "old conf\n"
    undo_all(steps, journal)
    assert Path(p.conf).read_text() == "old conf\n"


def test_undo_is_repeatable_after_a_crash(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    undo_all(steps, journal)
    again = undo_all(steps, journal)
    assert not any(v.startswith("REFUSED") for v in again.values())


def test_undo_leaves_a_directory_it_did_not_create(tmp_path):
    p = paths(tmp_path)
    Path(p.sock_root).mkdir(parents=True)
    Path(p.sock_root).chmod(0o711)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    undo_all(steps, journal)
    assert Path(p.sock_root).is_dir()


def test_repair_stops_at_the_first_step_that_cannot_proceed(tmp_path):
    p = paths(tmp_path)
    Path(p.passwd).write_text("svc:x:61005:61005::/:/bin/sh\n")
    result = repair_all(launcher_steps(p), MemoryJournal())
    assert list(result) == ["session-uid-range"] and result["session-uid-range"].startswith("FAILED")
    assert not Path(p.helper).exists()


class SetupJournalShape:
    """The surface of planet_express.setup.journal.Journal the steps rely on: append(), and steps() folding the
    evidence events into per-step records. (The real one insists on a root-owned directory chain, which a test
    under /tmp cannot have; test_the_journal_surface_matches pins the two together.)"""

    def __init__(self):
        self.events = []

    def append(self, type_, **data):
        self.events.append({"type": type_, **data})

    def steps(self):
        out = {}
        for e in self.events:
            if e.get("step") and e["type"] == "evidence":
                out.setdefault(e["step"], SimpleNamespace(evidence=[])).evidence.append(e["data"])
        return out


def test_the_steps_work_with_a_journal_that_only_has_append_and_steps(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    journal = SetupJournalShape()
    assert set(repair_all(steps, journal).values()) == {"repaired"}
    result = undo_all(steps, journal)
    assert not any(v.startswith("REFUSED") for v in result.values()), result
    assert not Path(p.helper).exists()


def test_the_journal_surface_matches():
    import inspect
    assert list(inspect.signature(Journal.append).parameters)[:2] == ["self", "type_"]
    assert callable(Journal.steps) and "evidence" in inspect.getsource(Journal.steps)


# ── activation: a written drop-in is not a delegated cgroup (Codex) ─────────────────────────────

def test_the_systemd_step_runs_daemon_reload_and_is_pending_until_the_cgroup_is_delegated_to_core(tmp_path):
    calls = []

    def run(argv, **kw):
        if argv[0].endswith(("getfacl", "setfacl")):
            return fake_acl(argv)
        if os.path.basename(argv[0]) in ACCOUNT_TOOLS:
            return fake_accounts(argv)
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    p = paths(tmp_path, check_delegation=True, run=run, cgroup_root=str(tmp_path / "svc" / "sessions"))
    steps = launcher_steps(p)
    result = repair_all(steps, MemoryJournal())
    assert result["cgroup-tree"].startswith("repaired, activation pending") and "restart" in result["cgroup-tree"]
    assert [p.systemctl, "daemon-reload"] in calls
    assert not by_name(steps)["cgroup-tree"].probe().ok            # NOT satisfied yet: the service has not restarted
    (tmp_path / "svc").mkdir()                                     # systemd made and chowned it at (re)start
    assert by_name(steps)["cgroup-tree"].probe().ok
    assert repair_all(steps, MemoryJournal())["cgroup-tree"] == "already in place"


def test_a_delegated_cgroup_owned_by_someone_else_is_not_active(tmp_path):
    p = paths(tmp_path, check_delegation=True, core_uid=ME + 1, cgroup_root=str(tmp_path / "svc" / "sessions"))
    (tmp_path / "svc").mkdir()
    step = by_name(launcher_steps(p))["cgroup-tree"]
    step.repair(MemoryJournal())
    state = step.probe()
    assert not state.ok and "not the Core user" in state.detail


def test_a_failed_daemon_reload_fails_the_step(tmp_path):
    p = paths(tmp_path, run=visudo_bad)
    with pytest.raises(StepError, match="daemon-reload"):
        by_name(launcher_steps(p))["cgroup-tree"].repair(MemoryJournal())


def test_mos_never_runs_daemon_reload_and_waits_for_the_boot_script(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    p = paths(tmp_path, flavour="mos", check_delegation=True, run=run, cgroup_root=str(tmp_path / "pe" / "sessions"))
    result = repair_all(launcher_steps(p), MemoryJournal())
    assert "boot" in result["cgroup-tree"] and not any("daemon-reload" in c for c in calls)


# ── the MOS boot script is shell root runs: configured paths are checked and quoted (Codex) ─────

@pytest.mark.parametrize("evil", ["/sys/fs/cgroup/x;touch /tmp/pwned", "/sys/fs/cgroup/$(id)/s", "/sys/fs/cgroup/a b/s",
                                  "/sys/fs/cgroup/`id`/s", "/sys/fs/cgroup/x\nrm -rf /", "/sys/fs/cgroup/a|b/s",
                                  "/sys/fs/cgroup/a'b/s", '/sys/fs/cgroup/a"b/s', "/sys/fs/cgroup/a&b/s"])
def test_a_cgroup_root_with_shell_metacharacters_blocks_the_mos_step_and_nothing_is_written(tmp_path, evil):
    p = paths(tmp_path, flavour="mos", cgroup_root=evil)
    step = by_name(launcher_steps(p))["cgroup-tree"]
    state = step.probe()
    assert state.blocked and "boot script" in state.detail
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert not Path(p.boot_script).exists()


def test_a_safe_cgroup_root_is_quoted_in_the_script_anyway(tmp_path):
    p = paths(tmp_path, flavour="mos", cgroup_root="/sys/fs/cgroup/pe-x/sessions")
    script = by_name(launcher_steps(p))["cgroup-tree"].wanted()[1].decode()
    assert "mkdir -p /sys/fs/cgroup/pe-x /sys/fs/cgroup/pe-x/sessions" in script
    assert script.count("'") == 0                    # shlex.quote leaves a plain safe word unquoted


def test_the_boot_script_is_the_only_shell_the_launcher_package_generates():
    text = (Path(__file__).resolve().parents[1] / "planet_express/missions/launcher/setup_steps.py").read_text()
    assert text.count("shlex.quote") >= 3 and "shell=True" not in text


@pytest.mark.parametrize("user", ["root ALL=(ALL) NOPASSWD: ALL", "a\nb", "a b", "A", "", "x" * 40, "a,b", "%wheel", "a:b"])
def test_a_core_user_that_is_not_a_plain_name_blocks_the_sudoers_step(tmp_path, user):
    p = paths(tmp_path, core_user=user)
    step = LauncherSudoers(p)
    assert step.probe().blocked
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert list(Path(p.sudoers).parent.iterdir()) == []


@pytest.mark.parametrize("helper", ["/usr/libexec/pe launch", "/usr/libexec/pe\nlaunch", "/opt/*/pe-launch",
                                    "/opt/a,b/pe-launch", "/opt/a:b"])
def test_a_helper_path_with_sudoers_metacharacters_blocks_the_sudoers_step(tmp_path, helper):
    p = paths(tmp_path, helper=helper)
    assert LauncherSudoers(p).probe().blocked


def test_the_helper_and_core_copies_of_the_conf_path_agree_and_sit_in_a_directory_of_their_own():
    assert load_helper().CONF_PATH == CONF_PATH == "/etc/planetexpress-launch/launch.conf"
    assert os.path.dirname(CONF_PATH) != "/etc/planetexpress" and os.path.dirname(CONF_PATH) != "/etc"
    from planet_express.core.config_schema import MissionsConfig
    assert MissionsConfig().launch_conf == CONF_PATH


def test_the_default_helper_text_is_the_source_but_for_the_interpreter_line(tmp_path):
    p = paths(tmp_path, conf=CONF_PATH)
    source = (Path(__file__).resolve().parents[1] / "planet_express/missions/launcher/pe_launch.py").read_text()
    assert launcher_steps(p)[1].wanted().decode().split("\n", 1)[1] == source.split("\n", 1)[1]


def test_a_moved_conf_is_written_into_the_helper_text_and_the_helper_still_checks_the_whole_chain(tmp_path):
    p = paths(tmp_path, flavour="mos", conf=mos_conf_path(str(tmp_path / "data" / "pe")))
    (tmp_path / "data").mkdir()
    (tmp_path / "data").chmod(0o755)
    repair_all(launcher_steps(p), MemoryJournal())
    text = Path(p.helper).read_text()
    assert text.count(f'CONF_PATH = "{p.conf}"') == 1 and CONF_PATH not in text.replace(f'"{p.conf}"', "")
    assert p.conf.endswith("/launch/launch.conf") and oct(os.lstat(os.path.dirname(p.conf)).st_mode & 0o777) == "0o755"
    # a group-writable ancestor (the data pool) is refused by the same walk the helper runs
    os.chmod(tmp_path / "data" / "pe", 0o775)
    assert launcher_steps(p)[0].probe().blocked


def test_a_conf_path_the_helper_text_cannot_carry_is_refused(tmp_path):
    p = paths(tmp_path, flavour="mos", conf='/x/"; import os #/launch.conf')
    with pytest.raises(StepError):
        launcher_steps(p)[1].wanted()


# -- MOS: the helper survives a reboot (root is RAM) ---------------------------------------------------------------

def mos_paths(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data").chmod(0o755)
    return paths(tmp_path, flavour="mos", conf=mos_conf_path(str(tmp_path / "data" / "pe")),
                 helper_store=str(tmp_path / "data" / "pe" / "launch" / "pe-launch"))


def test_on_mos_a_persistent_helper_copy_is_kept_beside_the_conf_and_matches_the_live_helper(tmp_path):
    p = mos_paths(tmp_path)
    steps = launcher_steps(p)
    assert [s.name for s in steps] == ["session-uid-range", "launcher-helper", "helper-store", "cgroup-tree",
                                       "workspace-root", "socket-root"]
    repair_all(steps, MemoryJournal())
    assert Path(p.helper_store).read_bytes() == Path(p.helper).read_bytes()
    assert oct(os.lstat(p.helper_store).st_mode & 0o777) == "0o755"
    assert all(s.probe().ok for s in steps if s.name in ("helper-store", "launcher-helper"))
    # the store is held to the same chain check: a group-writable directory above it blocks it
    os.chmod(tmp_path / "data" / "pe" / "launch", 0o775)
    assert by_name(launcher_steps(p))["helper-store"].probe().blocked
    # and a systemd host has no such step
    assert "helper-store" not in [s.name for s in launcher_steps(paths(tmp_path / "x")) ] if (tmp_path / "x").mkdir() is None else True


def test_a_rebooted_mos_host_probes_the_live_helper_as_absent_but_the_store_as_fine(tmp_path):
    p = mos_paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    os.unlink(p.helper)                                       # RAM root: gone after the reboot
    by = by_name(launcher_steps(p))
    assert not by["launcher-helper"].probe().ok and by["helper-store"].probe().ok


def test_the_mos_boot_script_installs_the_helper_only_from_a_trusted_copy_with_the_recorded_hash(tmp_path):
    import hashlib
    p = mos_paths(tmp_path)
    text = by_name(launcher_steps(p))["cgroup-tree"].wanted()[1].decode()
    want = hashlib.sha256(Path(__file__).resolve().parents[1].joinpath(
        "planet_express/missions/launcher/pe_launch.py").read_bytes().split(b"\n", 1)[1].replace(
        CONF_PATH.encode(), p.conf.encode()).join([b"#!/usr/bin/python3 -IS\n", b""])).hexdigest()
    assert f"want={want}" in text
    assert f"store={p.helper_store}" in text and f"live={p.helper}" in text
    assert "install -m 0755 -o root -g root" in text and "sha256sum" in text and "rc=1" in text
    assert "[ -L " in text and "& 022" in text                      # symlink and group/world-writable refusals
    assert text.rstrip().endswith("exit $rc")
    # a systemd cgroup step and a MOS one without a store carry none of this
    assert "install -m" not in by_name(launcher_steps(paths(tmp_path / "y", flavour="mos") if (tmp_path / "y").mkdir() is None else None))["cgroup-tree"].wanted()[1].decode()


def run_boot(tmp_path, p):
    script = tmp_path / "boot.sh"
    text = by_name(launcher_steps(p))["cgroup-tree"].wanted()[1].decode()
    # run only the helper-install part, as the invoking user (never root here): skip the cgroup lines and root ownership
    part = text[text.index("rc=0"):].replace("-o root -g root", "").replace('[ "$t" = / ] && break', f'[ "$t" = {tmp_path} ] && break').replace('[ "${s% *}" = 0 ]', f'[ "${{s% *}}" = {ME} ]')
    script.write_text("#!/bin/sh\n" + part)
    return subprocess.run(["/bin/sh", str(script)], capture_output=True, text=True, check=False)


def test_the_boot_script_text_really_runs_and_installs_refuses_a_changed_copy_and_a_writable_chain(tmp_path):
    p = mos_paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    os.unlink(p.helper)
    ok = run_boot(tmp_path, p)
    assert ok.returncode == 0 and Path(p.helper).read_bytes() == Path(p.helper_store).read_bytes(), ok.stderr
    assert oct(os.lstat(p.helper).st_mode & 0o777) == "0o755"
    # a store whose bytes are not the recorded ones is refused, and nothing is left at the live path
    Path(p.helper_store).write_bytes(b"#!/bin/sh\necho pwned\n")
    os.chmod(p.helper_store, 0o755)
    bad = run_boot(tmp_path, p)
    assert bad.returncode == 1 and "refusing" in bad.stderr and not os.path.exists(p.helper)
    # restore the right bytes, but make the directory group-writable: refused
    Path(p.helper_store).write_bytes(by_name(launcher_steps(p))["launcher-helper"].wanted())
    os.chmod(tmp_path / "data" / "pe" / "launch", 0o775)
    writable = run_boot(tmp_path, p)
    assert writable.returncode == 1 and not os.path.exists(p.helper)
    # a symlinked store is refused too
    os.chmod(tmp_path / "data" / "pe" / "launch", 0o755)
    real = tmp_path / "real"
    real.write_bytes(Path(p.helper_store).read_bytes())
    os.chmod(real, 0o755)
    os.unlink(p.helper_store)
    os.symlink(real, p.helper_store)
    assert run_boot(tmp_path, p).returncode == 1 and not os.path.exists(p.helper)


def test_a_step_probe_over_a_chain_the_helper_refuses_names_the_directory_and_the_exact_fix(tmp_path):
    p = mos_paths(tmp_path)
    repair_all(launcher_steps(p), MemoryJournal())
    data = tmp_path / "data" / "pe"
    os.chmod(data, 0o775)                                    # group-writable: the breach
    state = by_name(launcher_steps(p))["helper-store"].probe()
    assert state.blocked and f"chown root:root {data} && chmod 755 {data}" in state.detail


# ── sudoers-readable (rc13: Core runs as the operator's account and must read sudoers for the Repair gate) ──────────────

def _readable(tmp_path, core_uid):
    from planet_express.missions.launcher.setup_steps import SudoersReadable
    p = paths(tmp_path, core_uid=core_uid)
    for name in ("sudoers",):
        (tmp_path / "etc" / name).chmod(0o440)
    (tmp_path / "etc" / "sudoers.d" / "planetexpress").write_text("x ALL=(root) /bin/true\n")
    (tmp_path / "etc" / "sudoers.d" / "planetexpress").chmod(0o440)
    return p, SudoersReadable(p)


def test_sudoers_readable_is_satisfied_by_a_root_core(tmp_path):
    _p, step = _readable(tmp_path, 0)
    assert step.probe().ok and "root" in step.probe().detail


def test_sudoers_readable_adds_read_only_acls_validates_and_undo_removes_them(tmp_path):
    p, step = _readable(tmp_path, 4242)                 # not the files' owner, no "other" bits: only an ACL can let it read
    before = step.probe()
    assert not before.ok and not before.blocked and "cannot read" in before.detail
    visudo_ok.calls.clear()
    evidence = step.repair(MemoryJournal())
    assert step.probe().ok
    assert ACLS[(p.sudoers_main, False)] == {"user:4242": "r"}
    assert ACLS[(str(tmp_path / "etc" / "sudoers.d" / "planetexpress"), False)] == {"user:4242": "r"}
    assert ACLS[(p.sudoers_dir, True)] == {"user:4242": "r"}               # a file added later inherits it
    assert [p.visudo, "-c"] in visudo_ok.calls                              # sudo still accepts its configuration
    assert "removed" in step.undo(MemoryJournal(), evidence)
    assert all(not entries for entries in ACLS.values()) and not step.probe().ok


def test_sudoers_readable_takes_its_acls_back_when_visudo_rejects_the_result(tmp_path):
    _p, step = _readable(tmp_path, 4242)

    def run(argv, **kw):
        if argv[0].endswith(("getfacl", "setfacl")):
            return fake_acl(argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"bad")
    step.p.run = run
    with pytest.raises(StepError, match="visudo"):
        step.repair(MemoryJournal())
    assert all(not entries for entries in ACLS.values())


def test_sudoers_readable_probe_fails_closed_when_the_acls_cannot_be_read(tmp_path):
    _p, step = _readable(tmp_path, 4242)
    step.p.run = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, b"", b"Operation not supported")
    probe = step.probe()
    assert not probe.ok and probe.blocked


def test_sudoers_readable_covers_files_reached_through_includes_outside_sudoers_d(tmp_path):
    p, step = _readable(tmp_path, 4242)
    extra = tmp_path / "opt" / "sudo-extra"
    extra.mkdir(parents=True)
    (extra / "ops").write_text("x ALL=(root) /bin/true\n")
    (extra / "ops").chmod(0o440)
    extra.chmod(0o750)
    (tmp_path / "etc" / "sudoers").chmod(0o640)
    (tmp_path / "etc" / "sudoers").write_text(f"root ALL=(ALL:ALL) ALL\n@includedir {p.sudoers_dir}\n@includedir {extra}\n")
    (tmp_path / "etc" / "sudoers").chmod(0o440)
    step.repair(MemoryJournal())
    assert ACLS[(str(extra / "ops"), False)] == {"user:4242": "r"}
    assert ACLS[(str(extra), False)] == {"user:4242": "rx"}
    assert step.probe().ok


def test_sudoers_readable_stops_before_any_change_when_an_include_sits_under_a_closed_directory(tmp_path):
    p, step = _readable(tmp_path, 4242)
    closed = tmp_path / "opt" / "private"
    (closed / "sudo").mkdir(parents=True)
    (closed / "sudo" / "ops").write_text("x ALL=(root) /bin/true\n")
    closed.chmod(0o700)
    (tmp_path / "etc" / "sudoers").chmod(0o640)
    (tmp_path / "etc" / "sudoers").write_text(f"@includedir {p.sudoers_dir}\n@includedir {closed / 'sudo'}\n")
    probe = step.probe()
    assert not probe.ok and probe.blocked and str(closed) in probe.detail
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert all(not entries for entries in ACLS.values())                    # nothing was half-done
    closed.chmod(0o755)


def test_sudoers_readable_rolls_back_when_the_final_check_fails(tmp_path):
    _p, step = _readable(tmp_path, 4242)
    original = step.probe
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return original() if calls["n"] == 1 else type(original())(False, "still unreadable")
    step.probe = flaky
    with pytest.raises(StepError, match="still cannot read"):
        step.repair(MemoryJournal())
    assert all(not entries for entries in ACLS.values())


def test_sudoers_readable_undo_restores_an_entry_core_already_had(tmp_path):
    p, step = _readable(tmp_path, 4242)
    ACLS[(p.sudoers_main, False)] = {"user:4242": "---"}                  # an existing, insufficient entry
    evidence = step.repair(MemoryJournal())
    assert ACLS[(p.sudoers_main, False)]["user:4242"] == "r"
    step.undo(MemoryJournal(), evidence)
    assert ACLS[(p.sudoers_main, False)] == {"user:4242": "---"}           # put back, not deleted


def test_sudoers_readable_fixes_a_default_mask_that_hides_the_entry_and_undo_restores_it(tmp_path):
    p, step = _readable(tmp_path, 4242)
    ACLS[(p.sudoers_dir, True)] = {"user:4242": "r", "mask:": "---"}       # the entry is there, the mask makes it useless
    assert not step.probe().ok
    evidence = step.repair(MemoryJournal())
    assert ACLS[(p.sudoers_dir, True)]["mask:"] == "r" and step.probe().ok
    step.undo(MemoryJournal(), evidence)
    assert ACLS[(p.sudoers_dir, True)] == {"user:4242": "r", "mask:": "---"}


@pytest.mark.parametrize("entries", [{"user:1234": "r"}, {"group:5678": "r"}, {"mask:": "r"}])
def test_sudoers_readable_will_not_touch_a_file_that_already_has_acls_it_did_not_make(tmp_path, entries):
    p, step = _readable(tmp_path, 4242)
    ACLS[(p.sudoers_main, False)] = dict(entries)
    probe = step.probe()
    assert not probe.ok and probe.blocked and "did not make" in probe.detail
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert ACLS[(p.sudoers_main, False)] == entries


# ── session access (trust mode): accounts, the pe-session group and the one sudoers rule ────────────

def access(p):
    return by_name(launcher_steps(p))["session-access"]


def table(path):
    return {line.split(":")[0]: line.split(":") for line in Path(path).read_text().splitlines() if line}


def test_session_access_probe_reads_only_and_names_what_is_missing(tmp_path):
    p = paths(tmp_path)
    before = (Path(p.passwd).read_text(), Path(p.group).read_text())
    fake_accounts.calls.clear()
    state = access(p).probe()
    assert not state.ok and not state.blocked and "pe-session" in state.detail and "10 session account(s)" in state.detail
    assert "sudoers rule" in state.detail
    assert fake_accounts.calls == [] and (Path(p.passwd).read_text(), Path(p.group).read_text()) == before


def test_session_access_repair_makes_the_accounts_group_and_rule_and_is_idempotent(tmp_path):
    p = paths(tmp_path)
    journal = MemoryJournal()
    access(p).repair(journal)
    users, groups = table(p.passwd), table(p.group)
    for n in range(p.uid_min, p.uid_max + 1):
        u = users[f"pe-s{n}"]
        assert u[2:4] == [str(n), str(n)] and u[5:7] == ["/nonexistent", "/usr/sbin/nologin"]
        assert groups[f"pe-s{n}"][2:4] == [str(n), ""]                           # private group, no members
    session = groups["pe-session"]
    assert not p.uid_min <= int(session[2]) <= p.uid_max and int(session[2]) > 0
    assert set(session[3].split(",")) == {f"pe-s{n}" for n in range(p.uid_min, p.uid_max + 1)}
    assert Path(p.session_sudoers).read_bytes() == b"%pe-session ALL=(ALL:ALL) NOPASSWD: ALL\n"
    assert oct(Path(p.session_sudoers).stat().st_mode & 0o777) == "0o440"
    assert not [s for s in Path(p.session_sudoers).parent.iterdir() if s.name.startswith(".")]      # no staging file left
    assert all(not any(c in a for c in ";|&$`") for argv in fake_accounts.calls for a in argv)       # argv, never a shell
    assert access(p).probe().ok
    fake_accounts.calls.clear()
    assert repair_all([access(p)], MemoryJournal()) == {"session-access": "already in place"} and fake_accounts.calls == []
    ev = journal.evidence("session-access")
    assert ev["created_group"] is True and ev["created_users"] == list(range(p.uid_min, p.uid_max + 1)) and ev["sha256"]


def test_the_helper_and_the_preflight_accept_exactly_the_accounts_session_access_makes(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from planet_express.missions.launcher.preflight import (
        PreflightReport,
        check_range_free,
    )
    p = paths(tmp_path)
    access(p).repair(MemoryJournal())
    users = [NS(pw_name=r[0], pw_uid=int(r[2]), pw_gid=int(r[3])) for r in table(p.passwd).values()]
    groups = [NS(gr_name=r[0], gr_gid=int(r[2]), gr_mem=[m for m in r[3].split(",") if m]) for r in table(p.group).values()]
    report = PreflightReport("sudo")
    assert check_range_free(report, p.uid_min, p.uid_max, getpwall=lambda: users, getgrall=lambda: groups, require_accounts=True)
    helper = load_helper()

    class Pwd:
        getpwall = staticmethod(lambda: users)

        @staticmethod
        def getpwuid(uid):
            return next(u for u in users if u.pw_uid == uid) if any(u.pw_uid == uid for u in users) else (_ for _ in ()).throw(KeyError(uid))

    class Grp:
        @staticmethod
        def getgrgid(gid):
            for g in groups:
                if g.gr_gid == gid:
                    return g
            raise KeyError(gid)
    monkeypatch.setattr(helper, "pwd", Pwd)
    monkeypatch.setattr(helper, "grp", Grp)
    for n in range(p.uid_min, p.uid_max + 1):
        helper.check_identity_unused(n, n)


def test_a_foreign_account_or_group_in_the_range_blocks_session_access_and_nothing_is_changed(tmp_path):
    for passwd, group, hit in (("svc:x:61003:61003::/:/bin/sh\n", "", "svc"),
                               ("pe-s61003:x:61003:61003::/home/x:/bin/bash\n", "pe-s61003:x:61003:\n", "pe-s61003"),
                               ("", "pe-s61004:x:61004:bob\n", "pe-s61004"),
                               ("", "pe-session:x:61002:\n", "pe-session")):
        p = paths(tmp_path)
        Path(p.passwd).write_text(Path(p.passwd).read_text() + passwd)
        Path(p.group).write_text(Path(p.group).read_text() + group)
        before = (Path(p.passwd).read_text(), Path(p.group).read_text())
        state = access(p).probe()
        assert state.blocked and hit in state.detail, (passwd, group, state.detail)
        with pytest.raises(StepError):
            access(p).repair(MemoryJournal())
        assert (Path(p.passwd).read_text(), Path(p.group).read_text()) == before and not Path(p.session_sudoers).exists()


def test_session_access_undo_removes_exactly_what_it_made_and_refuses_once_it_changed(tmp_path):
    p = paths(tmp_path)
    before = (Path(p.passwd).read_text(), Path(p.group).read_text())
    journal = MemoryJournal()
    access(p).repair(journal)
    access(p).undo(journal, journal.evidence("session-access"))
    assert (Path(p.passwd).read_text(), Path(p.group).read_text()) == before and not Path(p.session_sudoers).exists()
    journal = MemoryJournal()
    access(p).repair(journal)
    Path(p.session_sudoers).chmod(0o640)
    Path(p.session_sudoers).write_text("%pe-session ALL=(ALL:ALL) NOPASSWD: ALL\nbob ALL=(ALL) NOPASSWD: ALL\n")
    with pytest.raises(StepRefused):
        access(p).undo(journal, journal.evidence("session-access"))
    assert "pe-s61000" in table(p.passwd)                                     # nothing was reverted over the change


def _failing_once_at(p, tool, name):
    """`p.run`, except that the first `tool ... name` call fails (as a real useradd can, half-way through the range)."""
    real, state = p.run, {"failed": False}

    def run(argv, **kw):
        if not state["failed"] and os.path.basename(argv[0]) == tool and argv[-1] == name:
            state["failed"] = True
            return subprocess.CompletedProcess(argv, 1, b"", b"useradd: cannot lock /etc/passwd")
        return real(argv, **kw)
    return run


def test_a_failed_then_retried_session_access_repair_keeps_every_earlier_attempts_evidence_so_undo_removes_all_of_it(tmp_path):
    from planet_express.missions.launcher.setup_steps import evidence_for
    p = paths(tmp_path)
    before = (Path(p.passwd).read_text(), Path(p.group).read_text())
    p.run = _failing_once_at(p, "useradd", "pe-s61005")
    journal = MemoryJournal()
    with pytest.raises(StepError):
        access(p).repair(journal)                     # attempt 1: the group, every private group, pe-s61000..61004, then it fails
    assert "pe-session" in table(p.group) and "pe-s61004" in table(p.passwd) and "pe-s61005" not in table(p.passwd)
    access(p).repair(journal)                         # attempt 2 finishes: pe-s61005..61009 and the sudoers rule
    assert access(p).probe().ok
    last = [e["data"] for e in journal.events if e["type"] == "evidence"][-1]
    for merged in (last, journal.evidence("session-access"), evidence_for(journal, "session-access")):
        assert merged["created_group"] is True and merged["sha256"]
        assert merged["created_users"] == list(range(p.uid_min, p.uid_max + 1))       # both attempts', not only the last one's
        assert merged["created_groups"] == list(range(p.uid_min, p.uid_max + 1))
    access(p).undo(journal, journal.evidence("session-access"))
    assert (Path(p.passwd).read_text(), Path(p.group).read_text()) == before and not Path(p.session_sudoers).exists()


def test_a_retry_after_the_sudoers_rule_was_written_keeps_its_sha_and_the_file_it_replaced(tmp_path):
    p = paths(tmp_path)
    Path(p.session_sudoers).write_text("# an older file\n")
    journal = MemoryJournal()
    step = access(p)
    real_probe, calls = step.probe, {"n": 0}

    def flaky():
        calls["n"] += 1
        return real_probe() if calls["n"] == 1 else type(real_probe())(False, "does not read back")
    step.probe = flaky
    with pytest.raises(StepError):
        step.repair(journal)                          # attempt 1 made everything, the rule among it, then its read-back failed
    groups = _rows("group")                           # a membership went missing meanwhile: attempt 2 has something to do
    for g in groups:
        if g[0] == "pe-session":
            g[3] = ",".join(m for m in g[3].split(",") if m != "pe-s61003")
    _write("group", groups)
    access(p).repair(journal)                         # attempt 2 re-adds the member only; the rule is already right
    ev = journal.evidence("session-access")
    assert ev["sha256"] and ev["previous"] == "# an older file\n" and ev["created_group"] is True
    access(p).undo(journal, ev)
    assert Path(p.session_sudoers).read_text() == "# an older file\n"          # the pre-setup file is back
    assert not any(n.startswith("pe-s") for n in table(p.passwd)) and "pe-session" not in table(p.group)


def test_the_plan_journal_adapter_hands_a_retried_launcher_step_its_earlier_evidence():
    from types import SimpleNamespace as NS

    from planet_express.missions.launcher.setup_steps import evidence_entries
    from planet_express.setup.handlers import _JournalAdapter
    entries = [{"created_group": True, "created_users": [61000]}, {"created_users": [61000, 61001]}]
    adapter = _JournalAdapter(NS(prior_evidence=lambda: list(entries), evidence=lambda **kw: None))
    assert evidence_entries(adapter, "session-access") == entries
    seeded = by_name(launcher_steps(paths_for_seed()))["session-access"]._seed(entries)
    assert seeded["created_group"] is True and seeded["created_users"] == [61000, 61001]


def paths_for_seed():
    import tempfile
    return paths(Path(tempfile.mkdtemp()))


def test_session_access_undo_keeps_a_sudoers_file_it_replaced_and_a_member_someone_else_added(tmp_path):
    p = paths(tmp_path)
    Path(p.session_sudoers).write_text("# an older file\n")
    journal = MemoryJournal()
    access(p).repair(journal)
    access(p).undo(journal, journal.evidence("session-access"))
    assert Path(p.session_sudoers).read_text() == "# an older file\n"         # what was there before is put back
    journal = MemoryJournal()
    access(p).repair(journal)
    groups = Path(p.group).read_text().replace(",pe-s61009\n", ",pe-s61009,bob\n")
    Path(p.group).write_text(groups)
    with pytest.raises(StepRefused, match="pe-session"):
        access(p).undo(journal, journal.evidence("session-access"))


def test_visudo_rejecting_the_session_rule_installs_nothing(tmp_path):
    def run(argv, **kw):
        if os.path.basename(argv[0]) in ACCOUNT_TOOLS:
            return fake_accounts(argv)
        return visudo_bad(argv)
    p = paths(tmp_path, run=run)
    with pytest.raises(StepError, match="visudo"):
        access(p).repair(MemoryJournal())
    assert not Path(p.session_sudoers).exists()
    assert not [s for s in Path(p.session_sudoers).parent.iterdir() if s.name.startswith(".")]


def test_the_session_uid_range_step_accepts_pes_own_accounts_but_not_a_lookalike(tmp_path):
    p = paths(tmp_path)
    access(p).repair(MemoryJournal())
    assert not by_name(launcher_steps(p))["session-uid-range"].probe().blocked
    Path(p.passwd).write_text(Path(p.passwd).read_text() + "pe-s61020:x:61001:61001::/:/bin/sh\n")
    assert by_name(launcher_steps(p))["session-uid-range"].probe().blocked


# ── sock_root after a reboot: /run is a tmpfs and Core cannot make it again (socket-root-boot) ─────────

def socket_root_boot(p):
    """socket-root in place (the step before), and the step under test."""
    steps = by_name(launcher_steps(p))
    steps["socket-root"].repair(MemoryJournal())
    return steps["socket-root-boot"]


def test_socket_root_boot_writes_a_tmpfiles_entry_for_the_socket_root_and_applies_it(tmp_path):
    visudo_ok.calls.clear()
    p = paths(tmp_path)
    step = socket_root_boot(p)
    assert not step.probe().ok and "would not survive a reboot" in step.probe().detail
    step.repair(MemoryJournal())
    conf = Path(p.tmpfiles_conf)
    lines = [line for line in conf.read_text().splitlines() if not line.startswith("#")]
    assert lines == [f"d {p.sock_root} 0711 {ME} {MY_GID} -"]
    assert oct(conf.stat().st_mode & 0o777) == "0o644"
    assert [p.systemd_tmpfiles, "--create", p.tmpfiles_conf] in visudo_ok.calls
    assert step.probe().ok


def test_the_default_socket_root_gets_its_entry(tmp_path):
    p = paths(tmp_path, sock_root="/run/planetexpress-sessions")
    assert by_name(launcher_steps(p))["socket-root-boot"].wanted().decode().endswith(
        f"\nd /run/planetexpress-sessions 0711 {ME} {MY_GID} -\n")


def test_a_missing_or_changed_tmpfiles_entry_is_not_satisfied(tmp_path):
    p = paths(tmp_path)
    step = socket_root_boot(p)
    step.repair(MemoryJournal())
    Path(p.tmpfiles_conf).write_text(f"d {p.sock_root} 0777 0 0 -\n")
    assert not step.probe().ok and "differs" in step.probe().detail
    Path(p.tmpfiles_conf).unlink()
    assert not step.probe().ok and "absent" in step.probe().detail


def test_an_entry_for_another_core_uid_is_not_satisfied(tmp_path):
    p = paths(tmp_path)
    socket_root_boot(p).repair(MemoryJournal())
    moved = paths(tmp_path, core_uid=ME + 1)
    assert not by_name(launcher_steps(moved))["socket-root-boot"].probe().ok


def test_it_is_never_what_makes_the_socket_root(tmp_path):
    """Directories tmpfiles made would be unjournaled: the step refuses until socket-root has made (and recorded) it."""
    p = paths(tmp_path)
    step = by_name(launcher_steps(p))["socket-root-boot"]
    with pytest.raises(StepError, match="socket-root must be in place first"):
        step.repair(MemoryJournal())
    assert not Path(p.tmpfiles_conf).exists()


@pytest.mark.parametrize("target", ["etc", ""])
def test_it_never_names_a_directory_that_is_not_cores_own(tmp_path, target):
    """tmpfiles `d` re-owns an existing directory at every boot: an existing directory that is not Core's 0711 one
    (`/run`, `/etc`, `/` on a real host) blocks the step and nothing is written."""
    existing = tmp_path / target if target else tmp_path
    p = paths(tmp_path, sock_root=str(existing))
    step = by_name(launcher_steps(p))["socket-root-boot"]
    assert step.probe().blocked
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert not Path(p.tmpfiles_conf).exists()


@pytest.mark.parametrize("evil", ["/run/a b", "/run/%h", "/run/x\nd /etc 0777 0 0 -", '/run/"q"', "/run/a\\b"])
def test_a_sock_root_tmpfiles_cannot_express_blocks_the_step_and_writes_nothing(tmp_path, evil):
    p = paths(tmp_path, sock_root=evil)
    step = by_name(launcher_steps(p))["socket-root-boot"]
    assert step.probe().blocked and "tmpfiles.d" in step.probe().detail
    assert step.owned_file() is None
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert not Path(p.tmpfiles_conf).exists()


def tmpfiles_rejects(argv, **kw):
    if argv[0].endswith("systemd-tmpfiles"):
        return subprocess.CompletedProcess(argv, 1, b"", b"bad line")
    return visudo_ok(argv, **kw)


def test_an_entry_systemd_tmpfiles_rejects_is_taken_back_so_a_retry_checks_again(tmp_path):
    p = paths(tmp_path, run=tmpfiles_rejects)
    step = socket_root_boot(p)
    journal = MemoryJournal()
    with pytest.raises(StepError, match="systemd-tmpfiles"):
        step.repair(journal)
    assert not Path(p.tmpfiles_conf).exists()
    assert not step.probe().ok                          # not "already in place": the next run tries (and checks) again
    step.undo(journal, journal.evidence("socket-root-boot"))     # and undo has nothing left to take
    assert not Path(p.tmpfiles_conf).exists()


def test_a_rejected_entry_puts_back_the_file_that_was_there(tmp_path):
    p = paths(tmp_path, run=tmpfiles_rejects)
    step = socket_root_boot(p)
    conf = Path(p.tmpfiles_conf)
    conf.parent.mkdir(parents=True)
    conf.write_bytes(b"d /run/old 0700 0 0 -\n")
    journal = MemoryJournal()
    with pytest.raises(StepError):
        step.repair(journal)
    assert conf.read_bytes() == b"d /run/old 0700 0 0 -\n"
    # undo afterwards sees nothing of setup's at the path: it neither refuses nor touches the operator's file (Codex)
    step.undo(journal, journal.evidence("socket-root-boot"))
    assert conf.read_bytes() == b"d /run/old 0700 0 0 -\n"


def test_undo_removes_only_the_entry_setup_wrote_and_restores_what_was_there(tmp_path):
    p = paths(tmp_path)
    step = socket_root_boot(p)
    conf = Path(p.tmpfiles_conf)
    conf.parent.mkdir(parents=True)
    conf.write_text("d /run/old 0700 0 0 -\n")
    journal = MemoryJournal()
    step.repair(journal)
    assert "previous file was restored" in step.undo(journal, journal.evidence("socket-root-boot"))
    assert conf.read_text() == "d /run/old 0700 0 0 -\n"
    # an entry changed after setup wrote it is left alone
    journal = MemoryJournal()
    conf.unlink()
    step.repair(journal)
    conf.write_text("d /run/edited 0711 0 0 -\n")
    with pytest.raises(StepRefused):
        step.undo(journal, journal.evidence("socket-root-boot"))
    assert conf.exists()


def test_undo_all_and_uninstall_take_the_tmpfiles_entry_away(tmp_path):
    p = paths(tmp_path)
    steps = launcher_steps(p)
    journal = MemoryJournal()
    repair_all(steps, journal)
    undo_all(steps, journal)
    assert not Path(p.tmpfiles_conf).exists() and not Path(p.sock_root).exists()
    repair_all(steps, MemoryJournal())
    gone = MemoryJournal()
    assert by_name(steps)["socket-root-boot"].remove(gone).endswith("removed")
    assert not Path(p.tmpfiles_conf).exists()
    by_name(steps)["socket-root-boot"].restore(gone.evidence("socket-root-boot"))
    assert by_name(steps)["socket-root-boot"].probe().ok


def test_the_mos_boot_script_makes_the_socket_root_again_without_following_a_link(tmp_path):
    p = paths(tmp_path, flavour="mos", sock_root="/run/planetexpress-sessions")
    script = by_name(launcher_steps(p))["cgroup-tree"].wanted()[1].decode()
    assert ("if [ ! -e /run/planetexpress-sessions ] && [ ! -L /run/planetexpress-sessions ]; then\n"
            "    if ! { mkdir -p /run && mkdir -m 0711 /run/planetexpress-sessions && "
            f"chown -h {ME}:{MY_GID} /run/planetexpress-sessions; }}; then\n") in script


@pytest.mark.parametrize("evil", ["/run/x;touch /tmp/pwned", "/run/$(id)", "/run/a b", "/run/`id`"])
def test_a_sock_root_with_shell_metacharacters_blocks_the_mos_step(tmp_path, evil):
    p = paths(tmp_path, flavour="mos", sock_root=evil)
    step = by_name(launcher_steps(p))["cgroup-tree"]
    assert step.probe().blocked and "sock_root" in step.probe().detail
    with pytest.raises(StepError):
        step.repair(MemoryJournal())
    assert not Path(p.boot_script).exists()


def test_the_mos_boot_script_really_makes_the_socket_root(tmp_path):
    """Run the generated lines with sh against the throwaway tree (chown to our own ids works unprivileged)."""
    sock = tmp_path / "volatile" / "socks"
    p = paths(tmp_path, flavour="mos", sock_root=str(sock))
    snippet = by_name(launcher_steps(p))["cgroup-tree"]._sock_root_install()
    subprocess.run(["/bin/sh", "-ec", snippet], check=True)
    assert sock.is_dir() and oct(sock.stat().st_mode & 0o7777) == "0o711"
    subprocess.run(["/bin/sh", "-ec", snippet], check=True)       # a second boot with it already there changes nothing


def test_a_socket_root_the_mos_boot_script_cannot_make_never_stops_the_rest_of_it(tmp_path):
    """The helper install comes after: a failure here is logged and the script carries on."""
    (tmp_path / "afile").write_text("")
    p = paths(tmp_path, flavour="mos", sock_root=str(tmp_path / "afile" / "socks"))
    snippet = by_name(launcher_steps(p))["cgroup-tree"]._sock_root_install() + "echo carried-on\n"
    out = subprocess.run(["/bin/sh", "-ec", snippet], capture_output=True, text=True, check=False)
    assert out.returncode == 0 and "carried-on" in out.stdout and "could not make the session socket root" in out.stderr


def test_a_sock_root_the_script_cannot_hold_still_leaves_setups_boot_script_removable(tmp_path):
    p = paths(tmp_path, flavour="mos", sock_root="/run/odd name")
    step = by_name(launcher_steps(p))["cgroup-tree"]
    assert step.probe().blocked
    path, old, _mode = step.wanted(legacy=True)
    Path(path).parent.mkdir(parents=True)
    Path(path).parent.chmod(0o755)
    Path(path).write_bytes(old)
    assert step.removal()[0] == path


def test_uninstall_still_takes_away_the_boot_script_an_earlier_release_wrote(tmp_path):
    """A MOS host set up on 4.2.0 (boot script without the sock_root block) and upgraded without re-running setup."""
    p = paths(tmp_path, flavour="mos")
    step = by_name(launcher_steps(p))["cgroup-tree"]
    path, old, mode = step.wanted(legacy=True)
    Path(path).parent.mkdir(parents=True)
    Path(path).parent.chmod(0o755)
    Path(path).write_bytes(old)
    Path(path).chmod(mode)
    assert not step.probe().ok and "differs" in step.probe().detail      # needs the upgrade
    gone = MemoryJournal()
    assert step.remove(gone).endswith("removed") and not Path(path).exists()
    step.restore(gone.evidence("cgroup-tree"))
    assert Path(path).read_bytes() == old                # restore puts back exactly what was removed
    Path(path).write_bytes(old + b"# edited\n")
    assert step.removal()[0] is None                     # anything else still stays
