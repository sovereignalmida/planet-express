"""Multi-host level 3 (docs/designs/multi-host-level-3.md): typed steps on another Docker host.

The fake host sits behind the REAL act channel: `ssh_act.run` builds the ssh argv, the fake "ssh" checks the `--` and splits the
one remote line back with shlex, and only then does a fake Docker answer. So every test here also exercises the shape table and
the quoting. Real Store, real PipelineState, real policy and engine.
"""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.agents import farnsworth as fw
from planet_express.application import command_service as cs_mod, remote_health
from planet_express.application.command_service import CommandService
from planet_express.core import config
from planet_express.core.config_schema import HostEntry, MultiHostConfig
from planet_express.core.store import Store
from planet_express.execution import engine, policy, remote, runbook as runbooks
from planet_express.integrations import ssh_act, ssh_hosts
from planet_express.integrations.notifier import FakeNotifier

ENGINE = "ENG-CASALAB-1"
ROOT = "/home/casaroot/stacks/arr4k"
FILE = f"{ROOT}/docker-compose.yml"


def _id(n: int) -> str:
    return f"{n:064x}"


# ── the fake host ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _compose_tail(argv):
    """The words after `docker compose -p P --project-directory D (-f F)+`; the directory is always the project's own."""
    assert argv[4] == "--project-directory" and argv[5] == ROOT, argv
    i = 2
    while argv[i] in ("-p", "--project-directory", "-f"):
        i += 2
    return argv[i:]


class FakeHost:
    def __init__(self):
        self.engine = ENGINE
        self.files = {FILE: "services: {}\n"}
        self.containers = {
            _id(1): self._c(_id(1), "CASA4K_SONARR", "arr4k", "sonarr4k"),
            _id(2): self._c(_id(2), "CASA4K_RADARR", "arr4k", "radarr4k"),
            _id(3): self._c(_id(3), "homepage", None, None),
        }
        self.extra_services: set[str] = set()
        self.downed: dict[str, list[dict]] = {}     # what `down` removed, so a later `up` creates it again (new IDs)
        self.lines: list[str] = []              # every remote line received
        self.drop_next_act = False              # the connection drops: ssh exits 255 (the act may or may not land)
        self.apply_dropped = True
        self.quiet_after_act = 0                # this many reads after the next act get no answer (live step 6)
        self.quiet = 0
        self.quiet_delay = 0                    # ...after this many reads that do answer
        self.daemon_down_after_act = False      # the host answers, but Docker does not
        self.on_act = None                      # called after the next act (a crash loop PE does not see)
        self.clock = 0
        # 3B: the image cache (reference or hold tag -> image ID), the registry a pull reads, what compose configures, and
        # images that crash-loop when a container is created from them.
        self.tags = {"lscr.io/linuxserver/sonarr4k:latest": "c" * 64, "lscr.io/linuxserver/radarr4k:latest": "c" * 64}
        self.registry: dict[str, str] = {}
        self.compose_image: dict[str, str] = {}
        self.bad_images: set[str] = set()
        self.on_up = None

    @staticmethod
    def _c(cid, name, project, service):
        labels = {}
        if project:
            labels = {"com.docker.compose.project": project, "com.docker.compose.service": service,
                      "com.docker.compose.project.config_files": FILE, "com.docker.compose.project.working_dir": ROOT,
                      "com.docker.compose.oneoff": "False", "secret.thing": "hunter2"}
        return {"id": cid, "name": "/" + name, "state": "running", "health": None, "restarts": 0,
                "started": "2026-12-13T10:00:00.000000001Z", "image": "sha256:" + "c" * 64, "labels": labels,
                "config_image": f"lscr.io/linuxserver/{service}:latest" if service else "ghcr.io/gethomepage/homepage:latest"}

    def bump(self, c):
        self.clock += 1
        c["started"] = f"2026-12-13T11:00:{self.clock:02d}.123456789Z"
        c["state"] = "running"

    def by_ref(self, ref):
        for c in self.containers.values():
            if c["id"] == ref or c["name"] == "/" + ref:
                return c
        return None

    def project(self, project):
        return [c for c in self.containers.values() if c["labels"].get("com.docker.compose.project") == project]

    def handle(self, argv):
        kind = ssh_act.classify(argv)
        assert kind is not None, argv                     # the channel never sends an unlisted shape
        if kind == "act" and self.drop_next_act:
            self.drop_next_act = False
            if self.apply_dropped:
                self._act(argv)
            return 255, "", "Connection to casalab closed by remote host."
        if kind == "act":
            if self.quiet_after_act or self.daemon_down_after_act or self.on_act:
                self.quiet, self.quiet_after_act = self.quiet_after_act, 0
                self.daemon_down, self.daemon_down_after_act = self.daemon_down_after_act, False
            result = self._act(argv)
            if self.on_act:
                self.on_act(), setattr(self, "on_act", None)
            return result
        elif getattr(self, "daemon_down", False):
            return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
        elif self.quiet and self.quiet_delay:
            self.quiet_delay -= 1
        elif self.quiet:
            self.quiet -= 1
            return 255, "", "ssh: connect to host casalab port 22: Connection timed out"
        if argv[:2] == ["docker", "info"]:
            return 0, json.dumps(self.engine) + "\n", ""
        if argv[:3] == ["docker", "image", "inspect"]:
            if argv[5] not in self.tags:
                return 1, "", f"Error: No such image: {argv[5]}"
            return 0, json.dumps("sha256:" + self.tags[argv[5]]) + "\n", ""
        if argv[:2] == ["docker", "inspect"]:
            c = self.by_ref(argv[4])
            if c is None:
                return 1, "", f"Error: No such object: {argv[4]}"
            return 0, json.dumps(c) + "\n", ""
        if argv[0] == "sha256sum":
            out = "".join(f"{hashlib.sha256(self.files[p].encode()).hexdigest()}  {p}\n" for p in argv[2:] if p in self.files)
            return (0 if all(p in self.files for p in argv[2:]) else 1), out, ""
        if argv[:2] == ["docker", "restart"]:
            return self._act(argv)
        project, tail = argv[3], _compose_tail(argv)
        members = self.project(project)
        if tail == ["config", "--services"]:
            declared = members + self.downed.get(project, [])       # the file declares them whether or not they run
            names = {c["labels"]["com.docker.compose.service"] for c in declared} | self.extra_services
            return 0, "".join(f"{n}\n" for n in sorted(names)), ""
        if tail[:3] == ["ps", "-a", "-q"]:
            ids = [c["id"] for c in members if len(tail) == 3 or c["labels"]["com.docker.compose.service"] == tail[3]]
            return 0, "".join(f"{i}\n" for i in ids), ""
        if tail[:3] == ["config", "--format", "json"]:
            return 0, json.dumps({"services": {tail[3]: {"image": self.configured(tail[3]),
                                                         "environment": {"API_KEY": "hunter2-secret"}}}}), ""
        raise AssertionError(argv)

    def configured(self, service):
        return self.compose_image.get(service, f"lscr.io/linuxserver/{service}:latest")

    def _act(self, argv):
        if argv[:2] == ["docker", "tag"]:
            self.tags[argv[3]] = argv[2]
            return 0, "", ""
        if argv[:3] == ["docker", "image", "rm"]:
            if self.tags.pop(argv[3], None) is None:
                return 1, "", f"Error: No such image: {argv[3]}"
            return 0, f"Untagged: {argv[3]}\n", ""
        if argv[:2] == ["docker", "restart"]:
            self.bump(self.by_ref(argv[2]))
            return 0, argv[2] + "\n", ""
        project, tail = argv[3], _compose_tail(argv)
        members = self.project(project)
        if tail[0] in ("restart", "start", "stop"):
            for c in members:
                if c["labels"]["com.docker.compose.service"] == tail[1]:
                    if tail[0] == "stop":
                        c["state"] = "exited"
                    elif tail[0] == "restart" or c["state"] != "running":
                        self.bump(c)
            return 0, "", ""
        if tail[0] == "pull":
            ref = self.configured(tail[1])
            if ref in self.registry:
                self.tags[ref] = self.registry[ref]
            return 0, "", ""
        if tail[:4] == ["up", "-d", "--pull", "never"]:
            for old in [c for c in members if c["labels"]["com.docker.compose.service"] == tail[4]]:
                image = self.tags[self.configured(tail[4])]
                del self.containers[old["id"]]
                self.clock += 1
                new = dict(old, id=f"{int(old['id'], 16) + 5000 + self.clock:064x}", image="sha256:" + image, restarts=0,
                           state="exited" if image in self.bad_images else "running")
                self.containers[new["id"]] = new
                new["started"] = f"2026-12-13T12:00:{self.clock:02d}.123456789Z"
            if self.on_up:
                self.on_up()
            return 0, "", ""
        if tail == ["up", "-d"]:
            for old in self.downed.pop(project, []) if not members else []:
                self.clock += 1
                new = dict(old, id=f"{int(old['id'], 16) + 1000:064x}")
                self.containers[new["id"]] = new
                self.bump(new)
            for c in members:
                if c["state"] != "running":
                    self.bump(c)
            return 0, "", ""
        if tail == ["down"]:
            self.downed[project] = members
            for c in members:
                del self.containers[c["id"]]
            return 0, "", ""
        raise AssertionError(argv)

    def subprocess_run(self, command, **_):
        """Stands in for subprocess.run(["ssh", ...]) inside ssh_act.run."""
        assert command[0] == "ssh" and "--" in command
        i = command.index("--")
        assert command[i + 1] == "casalab" and len(command) == i + 3
        line = command[i + 2]
        assert line.startswith(ssh_hosts._PATH)
        self.lines.append(line)
        rc, out, err = self.handle(shlex.split(line[len(ssh_hosts._PATH):]))
        return subprocess.CompletedProcess(command, rc, out.encode(), err.encode())


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def monotonic(self):
        return self.t


@pytest.fixture
def host(tmp_path, monkeypatch):
    fake = FakeHost()
    monkeypatch.setattr(config, "MULTI_HOST", MultiHostConfig(hosts=[HostEntry(name="CASALAB", ssh="casalab")]))
    path = tmp_path / "hosts.json"
    monkeypatch.setattr(config, "STATE_HOSTS", path)

    def write_snapshot():
        containers = [{"name": c["name"].lstrip("/"), "labels": {k: v for k, v in c["labels"].items()
                                                                if k.startswith("com.docker.compose.")},
                       "state": c["state"], "health": c["health"]} for c in fake.containers.values()]
        path.write_text(json.dumps({"hosts": [{"ssh": "casalab", "name": "CASALAB", "engine": {"id": ENGINE},
                                               "containers": containers, "error": None, "cause": None}]}))
    fake.write_snapshot = write_snapshot
    write_snapshot()
    monkeypatch.setattr(remote, "local_engine_id", lambda: "ENG-THIS-HOST")
    return fake


def docker_for(fake):
    return lambda alias: remote.RemoteDocker(alias, run=partial(ssh_act.run, runner=fake.subprocess_run))


class Env:
    def __init__(self, tmp_path, fake):
        self.store = Store(tmp_path / "data" / "planetexpress.db")
        self.store.init()
        self.notifier = FakeNotifier()
        self.state = fw.PipelineState()
        self.spawned = []
        self.service = CommandService(self.store, self.notifier, self.state, spawn=self._spawn,
                                      background=lambda fn: fn(), remote_docker=docker_for(fake))
        clock = FakeClock()
        self.service._remote_clock = remote._Clock(clock.sleep, clock.monotonic)
        self.owners_during_run = []

    def _spawn(self, fn, *args):
        self.owners_during_run.append((self.state.mutation_owner, self.state.host_mutations()))
        fn(*args)


@pytest.fixture
def env(tmp_path, host):
    return Env(tmp_path, host)


# ── characterization: nothing local moved ────────────────────────────────────────────────────────────────────────────────

LOCAL_PLAN = {"title": "Restart arr/sonarr", "artifacts": {}, "steps": [
    {"type": "service.restart", "params": {"stack": "arr", "service": "sonarr"},
     "binding": {"compose_path": "/srv/stacks/arr/docker-compose.yml", "compose_sha256": "a" * 64, "project": "arr",
                 "service": "sonarr", "container": "sonarr", "container_id": "b" * 64}},
    {"type": "check.container", "params": {"expect": "running"},
     "binding": {"compose_path": "/srv/stacks/arr/docker-compose.yml", "compose_sha256": "a" * 64, "project": "arr",
                 "service": "sonarr", "container": "sonarr", "container_id": "b" * 64}},
    {"type": "stack.up", "params": {"stack": "arr"},
     "binding": {"compose_path": "/srv/stacks/arr/docker-compose.yml", "compose_sha256": "a" * 64, "project": "arr",
                 "services": ["sonarr"]}}]}


def test_a_local_plan_hashes_and_keys_exactly_as_before_level_3():
    # Computed with the code at d3bb26e (before level 3): a local plan must not gain a field, so no approval changes.
    plan = runbooks.Runbook.model_validate(LOCAL_PLAN)
    assert runbooks.plan_sha256(plan) == "5826385665a6f279e41c983a4f8e39e6a62489e2817b73796dfedd265def5192"
    assert [runbooks._target_key(s, runbooks.STEP_TYPES[s.type]) for s in plan.steps] == ["arr/sonarr", "host", "stack:arr"]
    assert all("host" not in s.params for s in plan.steps)


def test_the_collectors_read_channel_is_unchanged():
    assert set(ssh_hosts.READ_COMMANDS) == {"info", "containers", "metrics"}


# ── the act channel's shapes ─────────────────────────────────────────────────────────────────────────────────────────

C = ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", FILE]

ALLOWED = [
    ["docker", "info", "--format", ssh_act.INFO_FORMAT],
    ["docker", "inspect", "--format", ssh_act.INSPECT_FORMAT, "CASA4K_SONARR"],
    ["docker", "inspect", "--format", ssh_act.INSPECT_FORMAT, _id(1)],
    ["sha256sum", "--", FILE, f"{ROOT}/docker-compose.override.yml"],
    [*C, "config", "--services"], [*C, "ps", "-a", "-q"], [*C, "ps", "-a", "-q", "sonarr4k"],
    [*C, "restart", "sonarr4k"], [*C, "start", "sonarr4k"], [*C, "stop", "sonarr4k"], [*C, "up", "-d"], [*C, "down"],
    ["docker", "restart", _id(3)],
    ["docker", "compose", "-p", "adguardsecondary", "--project-directory",
     "/boot/config/plugins/compose.manager/projects/AdGuardSecondary", "-f",
     "/boot/config/plugins/compose.manager/projects/AdGuardSecondary/docker-compose.yml", "ps", "-a", "-q"],
]

REFUSED = [
    [*C, "down", "-v"], [*C, "down", "--rmi", "all"], [*C, "up", "-d", "--remove-orphans"], [*C, "exec", "sonarr4k", "sh"],
    [*C, "restart", "-t0"], [*C, "restart", "sonarr4k;id"], [*C, "restart", "$(id)"], [*C, "restart", "a`id`"],
    [*C, "restart", "a\nb"], [*C, "pull", "-q"], [*C, "pull", "a", "b"],
    ["docker", "compose", "-p", "Arr4k", "--project-directory", ROOT, "-f", FILE, "down"],   # not a Compose project name
    ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", "relative.yml", "down"],
    ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", f"{ROOT}/../etc/x.yml", "down"],
    ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "down"],                 # no -f at all
    ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, *(["-f", FILE] * 9), "down"],   # more than 8 files
    ["docker", "compose", "-p", "arr4k", "-f", FILE, "down"],                  # no project directory
    ["docker", "compose", "-p", "arr4k", "--project-directory", "relative", "-f", FILE, "down"],
    ["docker", "compose", "-p", "arr4k", "--project-directory", f"{ROOT}/..", "-f", FILE, "down"],
    ["docker", "compose", "-p", "arr4k", "--env-file", "/x", "-f", FILE, "down"],
    ["docker", "restart", "homepage"],                                         # a name, not the bound full ID
    ["docker", "rm", "-f", _id(3)], ["docker", "volume", "prune"], ["docker", "inspect", "--format", "{{.Config.Env}}", "x"],
    ["docker", "info"], ["sha256sum", FILE], ["sh", "-c", "id"], ["rm", "-rf", "/"], [], "docker info",
]


@pytest.mark.parametrize("argv", ALLOWED, ids=lambda a: " ".join(a[:6]))
def test_the_act_channel_allows_exactly_the_listed_shapes(argv):
    assert ssh_act.classify(argv) in ("read", "act")


@pytest.mark.parametrize("argv", REFUSED, ids=lambda a: repr(a)[:60])
def test_anything_else_is_refused_before_ssh_starts(argv):
    called = []
    rc, _out, err = ssh_act.run("casalab", argv, timeout=5, runner=lambda *a, **k: called.append(a))
    assert ssh_act.classify(argv) is None and rc == ssh_act.REFUSED_EXIT and "refused" in err and called == []


def test_the_inspect_format_names_only_fields_of_dockers_typed_struct():
    # `.Id` is the JSON key, not the struct field: Docker then falls back to the raw map and fails on any container without a
    # healthcheck (found live on 4.11.0). The collector's own format never used it.
    assert "{{json .ID}}" in ssh_act.INSPECT_FORMAT and ".Id}}" not in ssh_act.INSPECT_FORMAT


def test_the_alias_comes_after_the_option_terminator_and_the_line_round_trips():
    argv = [*C, "restart", "sonarr4k"]
    command = ssh_act.ssh_argv("casalab", argv)
    assert command[:-2][-1] == "--" and command[-2] == "casalab"
    assert shlex.split(command[-1][len(ssh_hosts._PATH):]) == argv
    with pytest.raises(ValueError):
        ssh_act.ssh_argv("-oProxyCommand=x", argv)


def test_a_failed_ssh_says_why_in_plain_words():
    rc, _, err = ssh_act.run("casalab", [*C, "ps", "-a", "-q"], timeout=5, runner=lambda cmd, **k: subprocess.CompletedProcess(
        cmd, 255, b"", b"Host key verification failed."))
    assert rc == 255 and "host key does not match" in err


# ── the catalogue ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _remote_service_binding(**over):
    return {"host": {"alias": "casalab", "engine_id": ENGINE}, "project": "arr4k", "config_files": [FILE],
            "working_dir": ROOT, "compose_sha256": "d" * 64, "service": "sonarr4k", "container": "CASA4K_SONARR",
            "container_id": _id(1)} | over


def _step(kind="service.restart", params=None, binding=None):
    return {"type": kind, "params": params or {"host": "casalab", "stack": "arr4k", "service": "sonarr4k"},
            "binding": binding or _remote_service_binding()}


def _plan(*steps):
    return runbooks.Runbook.model_validate({"title": "t", "artifacts": {}, "steps": list(steps)})


def test_only_the_listed_steps_may_go_to_another_host():
    remote_capable = {k for k, v in runbooks.STEP_TYPES.items() if v.remote_binding is not None}
    assert remote_capable == {"service.restart", "service.start", "service.stop", "stack.up", "stack.down",
                              "check.container", "container.restart", "update.canary"}     # 3B: update.canary
    for kind in ("compose.write", "unit.action", "prune.safe", "stack.down_all", "check.log_since_start"):
        with pytest.raises(ValueError, match="cannot run on another host"):
            _plan({"type": kind, "params": {"host": "casalab", "stack": "arr4k"}, "binding": {}})


def test_a_remote_step_carries_its_host_in_the_key_and_the_binding_must_agree():
    plan = _plan(_step())
    assert runbooks._target_key(plan.steps[0], runbooks.STEP_TYPES["service.restart"]) == "@casalab/arr4k/sonarr4k"
    assert runbooks.runbook_host(plan) == "casalab"
    with pytest.raises(ValueError, match="host differs"):
        _plan(_step(binding=_remote_service_binding(host={"alias": "unraid", "engine_id": ENGINE})))
    with pytest.raises(ValueError, match="project differs"):
        _plan(_step(params={"host": "casalab", "stack": "other", "service": "sonarr4k"}))
    with pytest.raises(ValueError, match="outside the project"):
        _plan(_step(binding=_remote_service_binding(config_files=["/etc/docker-compose.yml"])))
    with pytest.raises(ValueError):
        _plan(_step(binding=_remote_service_binding(container_id="abc123")))        # a full ID only


def test_one_runbook_acts_on_one_host():
    local = LOCAL_PLAN["steps"][0]
    with pytest.raises(ValueError, match="same host"):
        _plan(_step(), local)


def test_container_restart_exists_only_on_another_host():
    with pytest.raises(ValueError):
        _plan({"type": "container.restart", "params": {"container": "homepage"},
               "binding": {"container": "homepage", "container_id": _id(3)}})


# ── policy ───────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("origin", ["planner", "chat", "amy", "install", "mission", "system", "zoidberg"])
def test_only_a_person_or_an_incident_card_may_act_on_another_host(origin):
    decision = policy.decide_runbook(_plan(_step()), origin)
    assert not decision.allowed and "may not act on another host" in decision.reason


def test_remote_tiers_are_the_local_ones_and_nothing_is_automatic():
    restart = _plan(_step())
    assert policy.decide_runbook(restart, "dashboard-direct").allowed
    assert not policy.decide_runbook(restart, "dashboard-direct").needs_approval
    card = policy.decide_runbook(restart, "incident")
    assert card.allowed and card.needs_approval and not card.automatic
    check = _plan(_step("check.container", {"host": "casalab", "expect": "running"}))
    assert not policy.decide_runbook(check, "incident").automatic
    assert policy.decide_runbook(restart, "incident").pairs == [("service.restart", "@casalab/arr4k/sonarr4k")]


def test_a_network_guarded_service_on_another_host_is_refused():
    guarded = _plan(_step(params={"host": "casalab", "stack": "adguardsecondary", "service": "adguardhome-secondary"},
                          binding=_remote_service_binding(project="adguardsecondary", service="adguardhome-secondary")))
    assert "network-guarded" in policy.decide_runbook(guarded, "dashboard-direct").reason


# ── binding and re-check ─────────────────────────────────────────────────────────────────────────────────────────────

def test_binding_reads_the_host_live_and_takes_the_project_from_the_labels(host):
    binding = remote.bind_service("casalab", "CASA4K_SONARR", docker=docker_for(host)("casalab"))
    assert binding["host"] == {"alias": "casalab", "engine_id": ENGINE}
    assert (binding["project"], binding["service"], binding["container_id"]) == ("arr4k", "sonarr4k", _id(1))
    assert binding["config_files"] == [FILE] and binding["working_dir"] == ROOT
    assert binding["compose_sha256"] == remote.compose_digest([hashlib.sha256(host.files[FILE].encode()).hexdigest()])
    assert not any(".Config.Env" in line for line in host.lines)


@pytest.mark.parametrize("why", ["unconfigured", "this_host", "engine", "guarded", "not_compose", "locality_unchecked",
                                 "local_engine", "local_unreadable", "env_file"])
def test_binding_refuses(host, monkeypatch, why):
    docker = docker_for(host)("casalab")
    alias, name = "casalab", "CASA4K_SONARR"
    if why == "unconfigured":
        alias = "unraid"
    elif why == "this_host":
        config.STATE_HOSTS.write_text(json.dumps({"hosts": [{"ssh": "casalab", "cause": "this_host", "engine": None}]}))
    elif why == "engine":
        host.engine = "SOMETHING-ELSE"
    elif why == "guarded":
        host.containers[_id(4)] = host._c(_id(4), "CASA_ADGUARD_SECONDARY", "adguardsecondary", "adguardhome-secondary")
        name = "CASA_ADGUARD_SECONDARY"
    elif why == "not_compose":
        name = "homepage"
    elif why == "locality_unchecked":
        record = json.loads(config.STATE_HOSTS.read_text())
        record["hosts"][0]["locality_checked"] = False
        config.STATE_HOSTS.write_text(json.dumps(record))
    elif why == "local_engine":
        monkeypatch.setattr(remote, "local_engine_id", lambda: ENGINE)       # the alias now reaches this very engine
    elif why == "local_unreadable":
        monkeypatch.setattr(remote, "local_engine_id", lambda: None)
    elif why == "env_file":
        host.containers[_id(1)]["labels"]["com.docker.compose.project.environment_file"] = f"{ROOT}/prod.env"
    with pytest.raises(remote.RemoteError):
        remote.bind_service(alias, name, docker=docker)


def test_container_restart_is_only_for_a_container_with_no_project(host):
    docker = docker_for(host)("casalab")
    assert remote.bind_container("casalab", "homepage", docker=docker)["container_id"] == _id(3)
    with pytest.raises(remote.RemoteError, match="restart its service"):
        remote.bind_container("casalab", "CASA4K_SONARR", docker=docker)


# ── end to end through the command service ──────────────────────────────────────────────────────────────────────────

def _steps(env, result):
    return env.store.list_steps(result.execution_id)


def test_a_direct_restart_on_another_host_runs_verified_under_that_hosts_slot(env, host):
    before = host.containers[_id(1)]["started"]
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    assert result.outcome == "started", result.message
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("passed", "applied"), step["reason"]
    assert host.containers[_id(1)]["started"] != before
    local_owner, hosts = env.owners_during_run[0]
    assert local_owner is None and list(hosts) == ["casalab"]          # the host's slot, never this host's lock
    assert env.state.host_mutations() == {}                              # released
    assert step["pre_state"]["engine_id"] == ENGINE and step["pre_state"]["started"] == before
    approval = env.store.get_approval(result.approval_id)
    assert approval["target_key"] == "@casalab/arr4k/sonarr4k" and "CASALAB" in approval["target_json"]


def test_a_container_recreated_after_binding_is_refused_and_nothing_runs(env, host, monkeypatch):
    real = env.service.build_remote_runbook

    def build_then_recreate(*a, **k):
        plan = real(*a, **k)
        old = host.containers.pop(_id(1))
        host.containers[_id(9)] = {**old, "id": _id(9)}
        return plan
    monkeypatch.setattr(env.service, "build_remote_runbook", build_then_recreate)
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "not_applied") and "recreated" in step["reason"]
    assert not any(" restart " in line for line in host.lines)


def test_a_compose_file_edited_after_binding_is_refused(env, host, monkeypatch):
    real = env.service.build_remote_runbook

    def build_then_edit(*a, **k):
        plan = real(*a, **k)
        host.files[FILE] += "# edited\n"
        return plan
    monkeypatch.setattr(env.service, "build_remote_runbook", build_then_edit)
    step = _steps(env, env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR",
                                                  operator="chris"))[0]
    assert step["effect"] == "not_applied" and "compose file changed" in step["reason"]


def test_another_engine_behind_the_alias_is_refused(env, host, monkeypatch):
    real = env.service.build_remote_runbook

    def build_then_swap(*a, **k):
        plan = real(*a, **k)
        host.engine = "A-DIFFERENT-MACHINE"
        return plan
    monkeypatch.setattr(env.service, "build_remote_runbook", build_then_swap)
    step = _steps(env, env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR",
                                                  operator="chris"))[0]
    assert step["effect"] == "not_applied" and "different Docker engine" in step["reason"]


def test_a_dropped_connection_after_dispatch_is_unknown_and_settles_when_the_host_answers(env, host):
    host.drop_next_act = True
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    sent = []
    assert remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab"), announce=sent.append) == 1
    step = _steps(env, result)[0]
    assert step["effect"] == "applied" and "restarted" in step["reason"] and "settled" in sent[0]
    assert remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab")) == 0     # once only


def test_a_short_loss_of_contact_while_verifying_is_ridden_out(env, host):
    # Live acceptance step 6 (4.12.1): the restart landed, then the next reads got no answer. A failed read is not a
    # verdict: verification keeps trying and passes once the host answers again.
    host.quiet_after_act = 3
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("passed", "applied"), step["reason"]
    assert host.quiet == 0


def test_no_contact_until_the_verify_timeout_is_unknown_never_a_failure_and_settles(env, host):
    host.quiet_after_act = 10_000
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert step["reason"].startswith("lost contact while verifying") and "timed out" in step["reason"]
    host.quiet = 0                                                         # the host answers again
    assert remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab")) == 1
    step = _steps(env, result)[0]
    assert step["effect"] == "applied" and "lost contact while verifying" in step["reason"]   # why it was unknown, kept


@pytest.mark.parametrize("kind", ["stack.up", "stack.down"])
def test_no_contact_while_verifying_a_stack_is_unknown(env, host, kind):
    host.containers[_id(2)]["state"] = "exited"
    host.quiet_after_act = 10_000
    result = env.service.request_remote(kind, "casalab", stack="arr4k", operator="chris", elevated=kind == "stack.down")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert step["reason"].startswith("lost contact while verifying")


def test_a_short_loss_of_contact_while_taking_a_stack_down_is_ridden_out(env, host):
    host.quiet_after_act = 2
    result = env.service.request_remote("stack.down", "casalab", stack="arr4k", operator="chris", elevated=True)
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("passed", "applied"), step["reason"]


def test_a_short_loss_of_contact_after_a_stack_was_first_read_is_ridden_out(env, host):
    host.containers[_id(2)]["state"] = "exited"
    host.quiet_after_act, host.quiet_delay = 3, 3        # the first full read (ps + two inspects) answers, then a gap
    result = env.service.request_remote("stack.up", "casalab", stack="arr4k", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("passed", "applied"), step["reason"]


def test_a_gap_before_a_stacks_first_read_cannot_be_a_pass(env, host):
    # A crash loop during the gap would be in the baselines: up and stable after it is unknown, not verified.
    host.containers[_id(2)]["state"] = "exited"
    host.quiet_after_act = 2
    result = env.service.request_remote("stack.up", "casalab", stack="arr4k", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert "restart count changed while PE could not see it" in step["reason"]


def test_a_restart_count_changed_during_the_gap_is_unknown(env, host):
    def crash_loop():
        host.containers[_id(1)]["restarts"] += 3
    host.quiet_after_act, host.on_act = 2, crash_loop
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert step["reason"].startswith("its restart count changed while PE could not see it")


def test_contact_back_too_late_to_fill_the_stability_window_is_unknown_not_unhealthy(env, host):
    host.quiet_after_act = 16                            # reads at 5..80 s get no answer; 85 and 90 answer, healthy
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert step["reason"].startswith("contact came back too late to finish verifying")


def test_an_error_the_host_answers_is_a_verdict_not_lost_contact(env, host):
    host.daemon_down_after_act = True
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("failed", "applied")
    assert "could not read it back" in step["reason"] and "Docker daemon" in step["reason"]
    assert "lost contact" not in step["reason"]


def test_a_dropped_connection_that_never_landed_settles_as_not_applied(env, host):
    host.drop_next_act, host.apply_dropped = True, False
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab"))
    assert _steps(env, result)[0]["effect"] == "not_applied"


def test_an_unknown_step_whose_container_is_gone_stays_unknown_and_is_said_once(env, host):
    host.drop_next_act = True
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    del host.containers[_id(1)]
    sent = []
    remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab"), announce=sent.append)
    step = _steps(env, result)[0]
    assert step["effect"] == "unknown" and "check it by hand" in step["reason"] and len(sent) == 1
    assert remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab"), announce=sent.append) == 0


def test_stop_then_start_on_another_host_and_the_stop_rolls_back(env, host):
    stop = env.service.request_remote("service.stop", "casalab", container="CASA4K_SONARR", operator="chris",
                                      elevated=True)
    assert stop.outcome == "started", stop.message
    assert _steps(env, stop)[0]["effect"] == "applied" and host.containers[_id(1)]["state"] == "exited"
    rolled = env.service.rollback(stop.execution_id, operator="chris")
    assert rolled.outcome == "started", rolled.message
    assert host.containers[_id(1)]["state"] == "running"


def test_stack_up_and_down_on_another_host(env, host):
    host.containers[_id(2)]["state"] = "exited"
    up = env.service.request_remote("stack.up", "casalab", stack="arr4k", operator="chris")
    step = _steps(env, up)[0]
    assert step["status"] == "passed", step["reason"]
    assert {o["container_name"] for o in step["output"]["services"]} == {"CASA4K_SONARR", "CASA4K_RADARR"}
    down = env.service.request_remote("stack.down", "casalab", stack="arr4k", operator="chris", elevated=True)
    assert _steps(env, down)[0]["status"] == "passed" and host.project("arr4k") == []


def test_a_stack_taken_down_by_pe_can_be_brought_back_up(env, host):
    down = env.service.request_remote("stack.down", "casalab", stack="arr4k", operator="chris", elevated=True)
    assert _steps(env, down)[0]["status"] == "passed"
    host.write_snapshot()                                    # the collector's next read: no container of arr4k is left
    assert env.store.last_remote_compose_files("casalab", "arr4k") == ([FILE], ROOT)
    up = env.service.request_remote("stack.up", "casalab", stack="arr4k", operator="chris")
    assert up.outcome == "started", up.message
    assert _steps(env, up)[0]["status"] == "passed", _steps(env, up)[0]["reason"]
    assert len(host.project("arr4k")) == 2
    # A project PE never saw, with no container, still cannot be bound.
    never = env.service.request_remote("stack.up", "casalab", stack="other", operator="chris")
    assert never.outcome != "started" and "knows no container" in never.message


def test_the_known_compose_files_are_checked_live_before_binding(env, host):
    env.service.request_remote("stack.down", "casalab", stack="arr4k", operator="chris", elevated=True)
    host.write_snapshot()
    del host.files[FILE]                                     # the compose file is gone from the host
    up = env.service.request_remote("stack.up", "casalab", stack="arr4k", operator="chris")
    assert up.outcome != "started" and host.project("arr4k") == []


def test_a_plain_restart_for_a_container_with_no_project(env, host):
    result = env.service.request_remote("container.restart", "casalab", container="homepage", operator="chris")
    step = _steps(env, result)[0]
    assert (step["status"], step["effect"]) == ("passed", "applied") and any("docker restart" in l for l in host.lines)


def test_stop_needs_the_passphrase_again_as_it_does_locally(env, host):
    result = env.service.request_remote("service.stop", "casalab", container="CASA4K_SONARR", operator="chris")
    assert result.outcome == "elevation_required" and host.containers[_id(1)]["state"] == "running"


def test_a_change_on_another_host_does_not_wait_for_this_hosts_lock(env, host):
    assert env.state.try_begin_mutation("act:local")
    result = env.service.request_remote("service.restart", "casalab", container="CASA4K_SONARR", operator="chris")
    assert result.outcome == "started"
    env.state.end_mutation("act:local")


def test_config_apply_and_one_host_slot_exclude_each_other(env, host):
    state = env.state
    assert state.try_begin_host_mutation("casalab", "@casalab:act:x")
    assert not state.try_begin_mutation("config-apply", require_idle=True)        # config apply waits
    assert state.try_begin_mutation("act:local")                                   # an ordinary local change does not
    assert not state.try_begin_host_mutation("casalab", "@casalab:act:y")         # one change per host
    state.end_mutation("act:local")
    state.end_host_mutation("casalab", "@casalab:act:x")
    assert state.try_begin_mutation("config-apply", require_idle=True)
    assert not state.try_begin_host_mutation("casalab", "@casalab:act:z")
    state.end_mutation("config-apply")


def test_releasing_a_host_slot_asks_for_a_read_of_that_host():
    state = fw.PipelineState()
    poked = []
    state.set_host_released(poked.append)
    assert state.try_begin_host_mutation("casalab", "o")
    state.end_host_mutation("casalab", "o")
    assert poked == ["casalab"]
    assert state.try_begin_host_mutation("casalab", "@casalab:act:direct:abc")
    assert state.snapshot()["changing"] == "a direct action on casalab"
    assert "on casalab" in state.host_busy_reason("casalab")


# ── incidents ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_which_typed_restart_fits_a_remote_container(host):
    assert cs_mod.remote_incident_step("casalab", "CASA4K_SONARR") == ("service.restart", {"container": "CASA4K_SONARR"})
    assert cs_mod.remote_incident_step("casalab", "homepage") == ("container.restart", {"container": "homepage"})
    assert cs_mod.remote_incident_step("casalab", "nope")[0] is None
    assert cs_mod.remote_incident_step("unraid", "x")[0] is None


def test_a_remote_incident_proposes_a_card_not_a_direct_run(env, host):
    result = env.service.propose_remote("service.restart", "casalab", container="CASA4K_SONARR", requested_via="incident",
                                        requested_by="chris")
    assert result.ok and result.created, result.reason
    row = env.store.get_approval(result.approval_id)
    assert row["status"] == "pending" and row["target_key"] == "@casalab/arr4k/sonarr4k"
    card = env.notifier.approval_requests[-1][0]
    assert "CASALAB · arr4k/sonarr4k" in card and "Risk: R1" in card
    decided = env.service.decide(result.approval_id, approve=True, decided_by="chris")
    assert decided.outcome == "started", decided.message
    assert env.store.list_steps(decided.execution_id)[0]["effect"] == "applied"


# ── the collector and health ─────────────────────────────────────────────────────────────────────────────────────────

def test_containers_a_change_acts_on_are_not_judged(tmp_path):
    inv = MultiHostConfig(hosts=[HostEntry(name="CASALAB", ssh="casalab")])
    import time as _time
    now = _time.time()
    record = {"ssh": "casalab", "name": "CASALAB", "read_at": now, "attempted_at": now, "engine": {"id": ENGINE},
              "metrics": {}, "error": None, "cause": None, "changing": ["CASA4K_SONARR"],
              "containers": [{"name": "CASA4K_SONARR", "state": "restarting", "health": None, "restarts": 3},
                             {"name": "CASA4K_RADARR", "state": "restarting", "health": None, "restarts": 3}]}
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"collected_at": now, "hosts": [record]}))
    entry = remote_health.assess(inv, path, now=now)[0]
    assert [p["name"] for p in entry["problems"]] == ["CASA4K_RADARR"]
    assert "CASA4K_SONARR" in entry["starting"]                          # its incident neither alerts nor closes


def test_the_collector_marks_changing_containers_and_settles_after_a_good_read(tmp_path):
    from planet_express.application import fleet_collector as fc
    inv = MultiHostConfig(hosts=[HostEntry(name="CASALAB", ssh="casalab")])
    info = '{"id":"ENG","name":"casalab","version":"29","os":"Ubuntu","arch":"x86_64","kernel":"7","ncpu":8,"mem":1,"root":"/var/lib/docker"}'
    answers = {"info": info, "containers": "", "metrics": "os Linux\nload 0.1 0.1 0.1\n"}
    settled = []
    col = fc.FleetCollector(inv, tmp_path / "hosts.json", read=lambda alias, name: answers[name], local_id=lambda: "LOCAL",
                            changing=lambda: {"casalab": ["CASA4K_SONARR"]}, on_host_read=settled.append)
    data = col.collect()
    assert data["hosts"][0]["changing"] == ["CASA4K_SONARR"] and settled == ["casalab"]


def test_a_poked_host_read_well_asks_for_a_rescan_so_the_incident_closes(tmp_path):
    from planet_express.application import fleet_collector as fc
    inv = MultiHostConfig(hosts=[HostEntry(name="CASALAB", ssh="casalab")])
    info = '{"id":"ENG","name":"casalab","version":"29","os":"Ubuntu","arch":"x86_64","kernel":"7","ncpu":8,"mem":1,"root":"/var/lib/docker"}'
    answers = {"info": info, "containers": "", "metrics": "os Linux\nload 0.1 0.1 0.1\n"}
    up = {"ok": False}

    def read(alias, name):
        if not up["ok"]:
            raise ssh_hosts.RemoteReadError("down", "no_contact")
        return answers[name]
    rescans = []
    col = fc.FleetCollector(inv, tmp_path / "hosts.json", read=read, local_id=lambda: "LOCAL", after_poke=rescans.append)
    col.collect()
    assert rescans == []                                     # no change finished: no extra scan
    col.poke("casalab")
    col.collect()                                            # the host did not answer: the wish is kept
    assert rescans == []
    up["ok"] = True
    col.collect()
    assert rescans == [["casalab"]]
    col.collect()
    assert rescans == [["casalab"]]                          # once per poke


def test_a_poke_ends_the_collectors_wait_early(tmp_path):
    from planet_express.application import fleet_collector as fc
    inv = MultiHostConfig(hosts=[])
    col = fc.FleetCollector(inv, tmp_path / "hosts.json", local_id=lambda: "LOCAL")
    passes = []
    col.collect = lambda: passes.append(1) or {}
    col._local_reading = lambda prev_local: {}
    stop = threading.Event()
    t = threading.Thread(target=col.loop, args=(stop,), daemon=True)
    t.start()
    for _ in range(50):
        if passes:
            break
        threading.Event().wait(0.02)
    col.poke("casalab")
    for _ in range(100):
        if len(passes) >= 2:
            break
        threading.Event().wait(0.02)
    stop.set()
    assert len(passes) >= 2


# ── Telegram ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_telegram_restart_at_host_proposes_a_card(env, host, monkeypatch):
    calls = []
    monkeypatch.setattr(env.service, "propose_remote", lambda *a, **k: calls.append((a, k)) or
                        cs_mod.ProposeResult(True, "abc", True, "awaiting approval"))
    fw._run_remote_request(env.service, env.notifier, "/restart", "casalab", "arr4k", "sonarr4k", "chris")
    assert calls == [(("service.restart", "casalab"), {"stack": "arr4k", "service": "sonarr4k",
                                                       "requested_via": "telegram", "requested_by": "chris"})]


def test_a_remote_container_found_by_project_and_service(host):
    assert remote.container_for("casalab", "arr4k", "sonarr4k") == "CASA4K_SONARR"
    with pytest.raises(remote.RemoteError):
        remote.container_for("casalab", "arr4k", "nope")


def test_engine_reconcile_after_a_core_restart_leaves_a_remote_step_unknown_for_the_collector(env, host, monkeypatch):
    # Core stopped mid-step: startup_reconcile marks it unknown (never guessed); the next good read of the host settles it.
    plan = env.service.build_remote_runbook("service.restart", "casalab", container="CASA4K_SONARR")
    result = env.store.create_direct_runbook_execution(
        action="runbook", target_key="@casalab/arr4k/sonarr4k", target={"title": "t"}, risk="R1", operator="chris",
        arrived_at=0, plan_json=runbooks.canonical_json(plan), plan_sha256=runbooks.plan_sha256(plan),
        origin="dashboard-direct")
    eid = result["execution"]["id"]
    env.store.create_steps(eid, plan.steps)
    pre = remote._pre(remote.RemoteDocker("casalab", run=partial(ssh_act.run, runner=host.subprocess_run))
                      .inspect("CASA4K_SONARR"), ENGINE)
    env.store.set_step_pre_state(eid, 1, pre)
    env.store.mark_step_dispatched(eid, 1)
    host.bump(host.containers[_id(1)])
    engine.startup_reconcile(env.store)
    assert env.store.list_steps(eid)[0]["effect"] == "unknown"
    remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab"))
    assert env.store.list_steps(eid)[0]["effect"] == "applied"


def test_a_compose_container_with_an_unusable_project_name_is_still_compose():
    from planet_express.application import multi_host
    odd = {"name": "x", "labels": {"com.docker.compose.project": "Has Spaces"}}
    plain = {"name": "homepage", "labels": {}}
    normal = {"name": "s", "labels": {"com.docker.compose.project": "arr4k"}}
    assert (multi_host._project(odd), multi_host._is_compose(odd)) == (None, True)
    assert (multi_host._project(plain), multi_host._is_compose(plain)) == (None, False)
    assert (multi_host._project(normal), multi_host._is_compose(normal)) == ("arr4k", True)


def test_the_hosts_tab_is_the_inventory_and_the_controls_live_in_the_overview_drawer():
    # docs/designs/multi-host-level-3-ui.md: no one-off control set; the Overview drawer's buttons carry data-host.
    root = Path(__file__).resolve().parent.parent
    hosts = (root / "templates" / "hosts.html").read_text()
    assert "data-remote-" not in hosts and "remote_controls.js" not in hosts and "READ-ONLY" not in hosts
    assert not (root / "static" / "remote_controls.js").exists()
    overview = (root / "templates" / "dashboard.html").read_text()
    assert 'data-drawer-for="{{ stack.key }}"' in overview and 'data-host="{{ stack.ssh }}"' in overview


def test_stacks_js_sends_a_control_with_a_host_to_that_hosts_route():
    import shutil
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parent.parent
    run = subprocess.run(["node", str(root / "tests/js/stacks.test.js")], capture_output=True, text=True, timeout=60, cwd=root,
                         check=False)
    assert run.returncode == 0 and "all passed" in run.stdout, run.stdout + run.stderr


# ── 3B: update.canary on another host (docs/designs/multi-host-level-3b.md) ─────────────────────────────────────────────

SONARR_REF = "lscr.io/linuxserver/sonarr4k:latest"
NEW = "d" * 64
OLD = "c" * 64


def _update(env, *, approve=True):
    proposed = env.service.propose_update("arr4k", "sonarr4k", host="casalab", requested_via="dashboard",
                                          requested_by="chris")
    assert proposed.ok and proposed.created, proposed.reason
    if not approve:
        return proposed, None
    decided = env.service.decide(proposed.approval_id, approve=True, decided_by="chris")
    assert decided.outcome == "started", decided.message
    return proposed, env.store.list_steps(decided.execution_id)[0]


def _hold(step):
    return step["pre_state"]["hold_tag"]


def _window(env, step):
    with env.store._connect() as conn:
        return dict(conn.execute("SELECT * FROM rollback_candidates WHERE execution_id=?",
                                 (step["execution_id"],)).fetchone())


@pytest.mark.parametrize("argv, kind", [
    (["docker", "image", "inspect", "--format", "{{json .Id}}", SONARR_REF], "read"),
    (["docker", "image", "inspect", "--format", "{{json .Id}}", "pe-hold/arr4k-sonarr4k:0123abcd"], "read"),
    (["docker", "tag", OLD, SONARR_REF], "act"),
    (["docker", "tag", OLD, "pe-hold/arr4k-sonarr4k:0123abcd"], "act"),
    (["docker", "image", "rm", "pe-hold/arr4k-sonarr4k:0123abcd"], "act"),
    ([*["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", FILE], "config", "--format", "json", "sonarr4k"],
     "read"),
    ([*["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", FILE], "pull", "sonarr4k"], "act"),
    ([*["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", FILE], "up", "-d", "--pull", "never",
      "sonarr4k"], "act"),
])
def test_the_3b_shapes_are_accepted_exactly(argv, kind):
    assert ssh_act.classify(argv) == kind


C3 = ["docker", "compose", "-p", "arr4k", "--project-directory", ROOT, "-f", FILE]


@pytest.mark.parametrize("argv", [
    ["docker", "image", "rm", "-f", "pe-hold/arr4k-sonarr4k:0123abcd"],
    ["docker", "image", "rm", SONARR_REF],                                 # never another repository
    ["docker", "image", "rm", "pe-hold/arr4k-sonarr4k:latest"],
    ["docker", "rmi", "pe-hold/arr4k-sonarr4k:0123abcd"],
    ["docker", "tag", "short", SONARR_REF],
    ["docker", "tag", OLD, "-f"],
    ["docker", "tag", OLD, "repo@sha256:" + "a" * 64],                     # a digest is not a tag to move
    ["docker", "tag", OLD, "a/../b:latest"],
    ["docker", "tag", OLD, SONARR_REF, "extra"],
    ["docker", "image", "inspect", "--format", "{{.Id}}", SONARR_REF],
    ["docker", "image", "inspect", "--format", "{{json .Id}}", "--", SONARR_REF],
    [*C3, "config", "--format", "json"],
    [*C3, "config", "--format", "yaml", "sonarr4k"],
    [*C3, "pull"], [*C3, "pull", "--quiet", "sonarr4k"],
    [*C3, "up", "-d", "--pull", "always", "sonarr4k"], [*C3, "up", "-d", "--pull", "never"],
    [*C3, "up", "-d", "--pull", "never", "sonarr4k", "radarr4k"],
])
def test_the_3b_shapes_refuse_anything_else(argv):
    assert ssh_act.classify(argv) is None


def test_a_hold_tag_is_a_valid_lowercase_repository_for_any_service_name():
    assert ssh_act.hold_tag("arr4k", "Sonarr_4K..x", "8d791a2fd692") == "pe-hold/arr4k-sonarr-4k-x:8d791a2f"
    assert ssh_act.is_hold(ssh_act.hold_tag("a", "b", "0123456789ab"))


def test_the_compose_config_is_read_for_its_image_only(host):
    docker = docker_for(host)("casalab")
    assert docker.compose_image("arr4k", [FILE], ROOT, "sonarr4k") == SONARR_REF


def test_a_clean_update_holds_the_old_image_then_releases_it_when_the_window_ends(env, host):
    host.registry[SONARR_REF] = NEW
    _proposed, step = _update(env)
    card = env.notifier.approval_requests[-1][0]
    assert "CASALAB" in card and "Update" in card
    assert (step["status"], step["effect"]) == ("passed", "applied"), step["reason"]
    assert step["output"] == {"image_reference": SONARR_REF, "old_image_id": OLD, "new_image_id": NEW}
    assert host.by_ref("CASA4K_SONARR")["image"] == "sha256:" + NEW
    hold = _hold(step)
    assert host.tags[hold] == OLD                                        # the old image is held on that host
    window = _window(env, step)
    assert window["host"] == "casalab" and window["hold_tag"] == hold and window["closed_at"] is None
    # Not released while the window is open (the grace period), released on the next good read after it ends.
    assert remote.release_holds(env.store, "casalab", docker=docker_for(host)("casalab")) == 0 and hold in host.tags
    env.store.close_rollback_candidate(step["execution_id"], step["n"])
    assert remote.release_holds(env.store, "casalab", docker=docker_for(host)("casalab")) == 1
    assert hold not in host.tags and remote.release_holds(env.store, "casalab", docker=docker_for(host)("casalab")) == 0
    # The compose config carries the environment (a secret here): none of it is kept anywhere PE writes.
    with env.store._connect() as conn:
        dump = json.dumps([dict(r) for r in conn.execute("SELECT * FROM execution_steps")]) + json.dumps(
            [dict(r) for r in conn.execute("SELECT * FROM events")])
    assert "hunter2" not in dump


def test_no_newer_image_changes_nothing(env, host):
    _, step = _update(env)
    assert (step["status"], step["effect"]) == ("passed", "not_applied") and "already on the current" in step["reason"]
    assert _window(env, step)["closed_at"] is not None


def test_a_failed_watch_rolls_back_to_the_held_image(env, host):
    host.registry[SONARR_REF] = NEW
    host.bad_images.add(NEW)
    _, step = _update(env)
    assert (step["status"], step["effect"]) == ("failed", "not_applied"), step["reason"]
    assert "rolled back" in step["reason"]
    assert host.by_ref("CASA4K_SONARR")["image"] == "sha256:" + OLD and host.tags[SONARR_REF] == OLD
    assert _window(env, step)["closed_at"] is not None


def test_a_missing_hold_stops_the_inverse_loudly(env, host):
    host.registry[SONARR_REF] = NEW
    host.bad_images.add(NEW)

    def remove_hold():
        for tag in [t for t in host.tags if t.startswith("pe-hold/")]:
            del host.tags[tag]
    host.on_up = remove_hold                       # something on the host removes PE's tag during the watch
    _, step = _update(env)
    assert (step["status"], step["effect"]) == ("failed", "unknown")
    assert "the old image is gone from casalab" in step["reason"] and "roll back by hand" in step["reason"]
    assert host.tags[SONARR_REF] == NEW                                   # no retag onto whatever is left
    window = _window(env, step)
    assert window["closed_at"] is None and window["expires_at"] >= 4e9      # held until a person settles it


def test_drift_during_the_pull_deploys_nothing(env, host):
    host.registry[SONARR_REF] = NEW
    real = host._act

    def pull_then_edit(argv):
        out = real(argv)
        if "pull" in argv:
            host.files[FILE] += "# edited\n"
        return out
    host._act = pull_then_edit
    _, step = _update(env)
    assert (step["status"], step["effect"]) == ("failed", "not_applied") and "compose file changed" in step["reason"]
    assert host.by_ref("CASA4K_SONARR")["image"] == "sha256:" + OLD


def test_no_answer_to_the_recreate_is_unknown_held_and_settled_by_the_next_read(env, host):
    host.registry[SONARR_REF] = NEW
    real = host.handle

    def drop_up(argv):
        if "never" in argv:
            real(argv)                                                    # it landed; the answer did not come back
            return 255, "", "Connection to casalab closed by remote host."
        return real(argv)
    host.handle = drop_up
    _, step = _update(env)
    assert (step["status"], step["effect"]) == ("failed", "unknown") and "got no answer" in step["reason"]
    assert _window(env, step)["expires_at"] >= 4e9
    host.handle = real
    assert remote.reconcile_host(env.store, "casalab", docker=docker_for(host)("casalab")) == 1
    settled = env.store.list_steps(step["execution_id"])[0]
    # The local rule: it runs the new image, but nobody watched it, so it stays unknown and held for a person.
    assert settled["effect"] == "unknown" and "never watched" in settled["reason"] and "by hand" in settled["reason"]
    assert _window(env, step)["expires_at"] >= 4e9


@pytest.mark.parametrize("phase, image, effect", [
    ("deploying", OLD, "not_applied"), ("rolling_back", OLD, "unknown"), ("deploying", NEW, "unknown"),
    ("pulled", "e" * 64, "unknown")])
def test_settling_a_remote_canary_follows_the_local_rule(host, phase, image, effect):
    host.by_ref("CASA4K_SONARR")["image"] = "sha256:" + image
    row = {"type": "update.canary", "params": {"host": "casalab", "stack": "arr4k", "service": "sonarr4k"},
           "binding": {"container": "CASA4K_SONARR"},
           "pre_state": {"engine_id": ENGINE, "phase": phase, "running_image_id": OLD, "pulled_image_id": NEW}}
    assert remote.settle_reason(row, docker_for(host)("casalab"))[0] == effect


def test_the_weekly_pass_never_runs_amy_on_this_host_and_marks_the_container_changing(env, host, monkeypatch):
    from planet_express.agents import zoidberg
    host.registry[SONARR_REF] = NEW
    host.bad_images.add(NEW)                                     # it fails, which is when Amy's hook would fire
    _weekly(monkeypatch)
    monkeypatch.setattr(env.service, "_on_failure", lambda *a, **k: pytest.fail("Amy investigated this host"))
    changing = []
    real = host._act

    def seen(argv):
        changing.append(env.service.remote_changing())
        return real(argv)
    host._act = seen
    results = zoidberg.run_remote_update_pass(env.state, env.service, sleep=lambda s: None)
    assert {r["service"]: r["status"] for r in results}["sonarr4k"] == "rolled_back"
    assert any("CASA4K_SONARR" in (c.get("casalab") or []) for c in changing)


def test_the_weekly_pass_leaves_a_stopped_container_stopped(env, host, monkeypatch):
    from planet_express.agents import zoidberg
    host.by_ref("CASA4K_RADARR")["state"] = "exited"
    host.write_snapshot()
    assert [s for _p, s, _c in zoidberg.remote_services("casalab")] == ["sonarr4k"]


def test_a_hold_is_kept_for_the_next_read_when_docker_there_is_down(env, host):
    host.registry[SONARR_REF] = NEW
    _, step = _update(env)
    env.store.close_rollback_candidate(step["execution_id"], step["n"])
    real = host._act
    host._act = lambda argv: ((1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
                              if argv[:3] == ["docker", "image", "rm"] else real(argv))
    assert remote.release_holds(env.store, "casalab", docker=docker_for(host)("casalab")) == 0
    host._act = real
    assert remote.release_holds(env.store, "casalab", docker=docker_for(host)("casalab")) == 1


def test_an_unexpected_error_after_the_recreate_keeps_the_window_held(env, host, monkeypatch):
    host.registry[SONARR_REF] = NEW
    monkeypatch.setattr(remote, "_watch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk I/O error")))
    proposed = env.service.propose_update("arr4k", "sonarr4k", host="casalab", requested_via="dashboard",
                                          requested_by="chris")
    decided = env.service.decide(proposed.approval_id, approve=True, decided_by="chris")
    with env.store._connect() as conn:
        window = dict(conn.execute("SELECT * FROM rollback_candidates WHERE execution_id=?",
                                   (decided.execution_id,)).fetchone())
    assert window["closed_at"] is None and window["expires_at"] >= 4e9


def test_a_bare_yaml_off_reads_as_off():
    import yaml
    entry = HostEntry.model_validate({"name": "X", "ssh": "x", **yaml.safe_load("updates: off")})
    assert entry.updates == "off"
    with pytest.raises(ValueError):
        HostEntry.model_validate({"name": "X", "ssh": "x", **yaml.safe_load("updates: on")})


def test_a_digest_pinned_service_gets_no_card(env, host):
    host.by_ref("CASA4K_SONARR")["config_image"] = "lscr.io/linuxserver/sonarr4k@sha256:" + "a" * 64
    host.compose_image["sonarr4k"] = "lscr.io/linuxserver/sonarr4k@sha256:" + "a" * 64
    proposed = env.service.propose_update("arr4k", "sonarr4k", host="casalab", requested_via="dashboard",
                                          requested_by="chris")
    assert not proposed.ok and "not a canary-eligible" in proposed.reason
    assert not env.notifier.approval_requests


def test_a_reference_compose_does_not_configure_gets_no_card(env, host):
    host.compose_image["sonarr4k"] = "lscr.io/linuxserver/sonarr4k:4.0"
    proposed = env.service.propose_update("arr4k", "sonarr4k", host="casalab", requested_via="dashboard",
                                          requested_by="chris")
    assert not proposed.ok and "compose configures" in proposed.reason


def test_a_remote_window_does_not_block_this_hosts_prune(env, host):
    host.registry[SONARR_REF] = NEW
    _update(env)
    assert env.store.open_rollback_candidates(env.store._clock() + 1)          # the remote window is open...
    assert env.store.any_open_rollback_candidate(env.store._clock() + 1) is False   # ...and this host may prune


def test_startup_reconcile_never_inspects_a_remote_canary_locally(env, host, monkeypatch):
    monkeypatch.setattr(engine, "_reconcile_canary", lambda *a: pytest.fail("inspected locally"))
    row = {"execution_id": "e" * 12, "n": 1, "status": "dispatched", "type": "update.canary",
           "params": {"host": "casalab", "stack": "arr4k", "service": "sonarr4k"}}
    finished, held = [], []

    class S:
        def unfinished_steps(self):
            return [row]

        def finish_step(self, *a, **k):
            finished.append(k)

        def hold_rollback_candidate(self, *a):
            held.append(a)

        def close_rollback_candidate(self, *a):
            pytest.fail("closed a remote window")

        def reconcile_reserved_attempts(self):
            return {}
    engine.startup_reconcile(S())
    assert finished[0]["effect"] == "unknown" and "casalab" in finished[0]["reason"] and held


def test_guarded_adguard_on_another_host_is_a_card_with_its_preface_and_never_weekly(env, host, monkeypatch):
    host.containers[_id(7)] = host._c(_id(7), "adguard-secondary", "adguard", "adguardhome")
    host.containers[_id(7)]["labels"]["com.docker.compose.project.config_files"] = FILE
    host.tags["lscr.io/linuxserver/adguardhome:latest"] = OLD
    host.write_snapshot()
    proposed = env.service.propose_update("adguard", "adguardhome", host="casalab", requested_via="dashboard",
                                          requested_by="chris")
    assert proposed.ok, proposed.reason
    assert any("carries your network" in text for text in env.notifier.notifications)
    plan = env.service.build_remote_runbook("update.canary", "casalab", stack="adguard", service="adguardhome",
                                            allow_guarded_update=True)
    assert not policy.decide_runbook(plan, "zoidberg").allowed
    assert not policy.decide_runbook(plan, "dashboard-direct").allowed      # a card, never a direct run
    with pytest.raises(remote.RemoteError, match="network-guarded"):
        env.service.build_remote_runbook("update.canary", "casalab", stack="adguard", service="adguardhome")


def _weekly(monkeypatch, value="weekly"):
    monkeypatch.setattr(config, "MULTI_HOST", MultiHostConfig(hosts=[HostEntry(name="CASALAB", ssh="casalab",
                                                                                updates=value)]))


def test_the_one_remote_automatic_rule(env, host, monkeypatch):
    plan = env.service.build_remote_runbook("update.canary", "casalab", stack="arr4k", service="sonarr4k")
    assert not policy.decide_runbook(plan, "zoidberg").allowed            # off by default
    _weekly(monkeypatch)
    decision = policy.decide_runbook(plan, "zoidberg")
    assert decision.allowed and decision.automatic
    restart = env.service.build_remote_runbook("service.restart", "casalab", stack="arr4k", service="sonarr4k")
    assert not policy.decide_runbook(restart, "zoidberg").allowed         # only updates
    for origin in ("system", "planner", "amy", "mission", "dashboard", "telegram"):
        assert not policy.decide_runbook(plan, origin).automatic


def test_updates_weekly_needs_a_docker_host():
    with pytest.raises(ValueError):
        HostEntry(name="SOLAR", ssh="solar", docker=False, updates="weekly")
    with pytest.raises(ValueError):
        HostEntry(name="X", updates="weekly")
    with pytest.raises(ValueError):
        HostEntry(name="X", ssh="x", updates="daily")
    assert HostEntry(name="X", ssh="x").updates == "off"


def test_the_weekly_pass_on_another_host_takes_its_slot_and_updates_each_service(env, host, monkeypatch):
    from planet_express.agents import zoidberg
    host.registry[SONARR_REF] = NEW
    assert zoidberg.weekly_hosts() == []                                  # off: never read
    _weekly(monkeypatch)
    seen = []
    real = env.service.run_automatic

    def run(*a, **k):
        seen.append(env.state.host_mutations())
        return real(*a, **k)
    monkeypatch.setattr(env.service, "run_automatic", run)
    results = zoidberg.run_remote_update_pass(env.state, env.service, sleep=lambda s: None)
    by = {r["service"]: r for r in results}
    assert by["sonarr4k"]["status"] == "updated" and by["sonarr4k"]["host"] == "casalab"
    assert by["radarr4k"]["status"] == "no_change"
    assert all(s == {"casalab": "zoidberg-weekly"} for s in seen) and env.state.host_mutations() == {}
    assert "casalab: arr4k/sonarr4k" in zoidberg.summarize_pass(results, title="Weekly update pass, other hosts")


def test_a_busy_host_is_skipped_for_the_week(env, host, monkeypatch):
    from planet_express.agents import zoidberg
    _weekly(monkeypatch)
    assert env.state.try_begin_host_mutation("casalab", "someone")
    results = zoidberg.run_remote_update_pass(env.state, env.service, sleep=lambda s: None)
    assert results == [{"host": "casalab", "stack": "*", "service": "*", "status": "skipped",
                        "reason": "casalab was busy; next week's pass tries again"}]


def test_migration_6_to_7_reads_existing_windows_as_local(tmp_path):
    import sqlite3

    from planet_express.core.store import write_snapshot_marker
    path = tmp_path / "pe.db"
    store = Store(path)
    store.init()
    with sqlite3.connect(path) as conn:                    # make it a v6 database with one window from before
        for column in ("host", "hold_tag", "hold_released_at", "hold_note"):
            conn.execute(f"ALTER TABLE rollback_candidates DROP COLUMN {column}")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO rollback_candidates (execution_id, step_n, stack, service, image_reference, old_image_id,"
                     " created_at, expires_at) VALUES ('e', 1, 's', 'v', 'r:1', ?, 1, 4e9)", ("a" * 64,))
        conn.execute("PRAGMA user_version = 6")
    write_snapshot_marker(path)
    Store(path).init()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert conn.execute("SELECT host, hold_tag FROM rollback_candidates").fetchall() == [(None, None)]
    assert Store(path).any_open_rollback_candidate(2) is True                # an old window still blocks this host's prune
