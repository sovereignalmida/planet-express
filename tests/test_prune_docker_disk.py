"""4.8.1: safe prune watches the disk Docker's data is on, not / (docs/designs/v4.8.1-prune-watches-docker-disk.md).

casaMediaServer, 2026-12-10: Docker's root had moved to /home/docker-root; /home sat at 80% with 67 GB of unused images
while / was at 12%, and the gate, which read only /, never opened."""

import json
import os
import sys
from pathlib import Path

import pytest
from scan_helpers import as_scan, without_pre_5_cert_names

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
os.environ.setdefault("CASA_CONFIG", str(HERE.parent / "config.example.yaml"))

from planet_express.agents import farnsworth as fw, leela
from planet_express.core.incidents import scan_id
from planet_express.core.state_models import DiskRow, DockerDisk, MonitorSnapshot
from planet_express.integrations.notifier import FakeNotifier

GOLDEN = json.loads((HERE / "data" / "v4_6_parity" / "golden.json").read_text())


def _scan(*, home: int, root: int, docker_mount: str | None = "/home", with_home_row: bool = True):
    disk = [{"mount": "/", "source": "/dev/sdb2", "used_pct": root}]
    if with_home_row:
        disk.append({"mount": "/home", "source": "/dev/sdb3", "used_pct": home})
    docker_disk = {"rows": []}
    if docker_mount is not None:
        docker_disk |= {"root_dir": f"{docker_mount.rstrip('/')}/docker-root", "root_mount": docker_mount}
    return as_scan(disk=disk, docker_disk=docker_disk)


# -- the gate -----------------------------------------------------------------------------------------------------------------
def test_docker_disk_at_the_threshold_opens_the_gate_with_root_nearly_empty():
    alert = fw._docker_disk_alert(_scan(home=80, root=12))
    assert alert is not None and alert.mount == "/home" and alert.used_pct == 80


def test_a_full_root_does_not_open_the_gate_when_docker_is_elsewhere():
    # A prune frees nothing on / here.
    assert fw._docker_disk_alert(_scan(home=79, root=95)) is None


@pytest.mark.parametrize("docker_disk", [None, {"rows": []}])
def test_without_dockers_mount_the_gate_reads_root_as_before(docker_disk):
    disk = [{"mount": "/", "used_pct": 85}, {"mount": "/home", "used_pct": 95}]
    alert = fw._docker_disk_alert(as_scan(disk=disk, docker_disk=docker_disk))
    assert alert is not None and alert.mount == "/"
    assert fw._docker_disk_alert(as_scan(disk=[{"mount": "/", "used_pct": 79}], docker_disk=docker_disk)) is None


def test_docker_on_root_behaves_as_it_always_did():
    assert fw._docker_disk_alert(_scan(home=95, root=80, docker_mount="/")).mount == "/"
    assert fw._docker_disk_alert(_scan(home=95, root=79, docker_mount="/")) is None


def test_no_reading_for_dockers_mount_keeps_the_gate_shut_and_says_so(caplog):
    assert fw._docker_disk_alert(_scan(home=0, root=99, with_home_row=False)) is None
    assert "no reading for /home" in caplog.text


# -- the messages name the disk -----------------------------------------------------------------------------------------------
class _Commands:
    class _Store:
        def any_open_rollback_candidate(self, now):
            return False

    _store = _Store()

    def __init__(self):
        self.runs = []

    def run_automatic(self, runbook, *, origin, target_key, operator=None):
        from planet_express.application.command_service import AutomaticResult
        self.runs.append((origin, target_key))
        return AutomaticResult("passed", "freed 60GB", "e1", [])


@pytest.fixture
def state():
    s = fw.PipelineState()
    s.transition(fw.PipelineState.RUNNING)
    return s


@pytest.mark.parametrize(("mount", "words"), [("/home", "Docker's disk (/home) was at 83%"), ("/", "Root disk was at 83%")])
def test_the_prune_message_names_the_disk_it_freed(monkeypatch, state, mount, words):
    monkeypatch.setattr(fw, "_has_incomplete_stacks", lambda snap: False)
    monkeypatch.setattr(fw, "_safe_to_prune", lambda snap: True)
    scan = _scan(home=83, root=83, docker_mount=mount)
    commands, notifier = _Commands(), FakeNotifier()
    assert fw.maybe_run_safe_prune(scan, notifier, state, commands)
    assert commands.runs == [("system", "prune:safe")]
    [message] = notifier.notifications
    assert words in message


def test_after_a_prune_the_disk_is_measured_again_including_dockers_mount(monkeypatch):
    seen = {}
    scan = _scan(home=83, root=12)
    monkeypatch.setattr(fw.leela, "run_full", lambda: scan)
    monkeypatch.setattr(fw, "maybe_run_safe_prune", lambda *a: True)
    monkeypatch.setattr(fw.leela, "check_disk",
                        lambda always=(): seen.update(always=list(always)) or [DiskRow(mount="/home", used_pct=72)])
    monkeypatch.setattr(fw.hermes, "analyze", lambda s: {"findings": []})
    monkeypatch.setattr(fw.hermes, "save_findings", lambda f: None)
    fw.run_pipeline(FakeNotifier(), fw.PipelineState())
    assert seen["always"] == ["/home"]


# -- Leela: where Docker's data is, and that mount always measured --------------------------------------------------------
def _fake_run(answers):
    def run(cmd, timeout=30, env=None):
        key = cmd if isinstance(cmd, str) else " ".join(cmd)
        for prefix, answer in answers.items():
            if key.startswith(prefix):
                return answer
        raise AssertionError(f"unexpected command {key}")
    return run


DF = """Filesystem     Mounted on Use%
/dev/sdb2      /           12%
/dev/sdb3      /home       80%
/dev/sdd1      /srv/docker 91%
tmpfs          /run         1%"""


def test_docker_root_reads_the_directory_and_its_mount(monkeypatch, tmp_path):
    monkeypatch.setattr(leela, "_run", _fake_run({
        "docker info": (0, str(tmp_path), ""),
        f"df --output=target {tmp_path}": (0, "Mounted on\n/home", ""),
    }))
    assert leela.docker_root() == (str(tmp_path), "/home")


@pytest.mark.parametrize("answers", [
    {"docker info": (1, "", "Cannot connect to the Docker daemon")},
    {"docker info": (0, "", "")},
    {"docker info": (0, "{root}", ""), "df --output=target": (1, "", "df: no such file")},
    {"docker info": (0, "{root}", ""), "df --output=target": (0, "Mounted on", "")},
])
def test_docker_root_is_none_when_it_cannot_be_read(monkeypatch, tmp_path, answers):
    answers = {k: (rc, out.format(root=tmp_path), err) for k, (rc, out, err) in answers.items()}
    monkeypatch.setattr(leela, "_run", _fake_run(answers))
    assert leela.docker_root() is None


def test_a_docker_root_that_is_not_on_this_host_is_not_measured_here(monkeypatch, tmp_path):
    # DOCKER_HOST or a Docker Desktop context: the engine's path names a directory in another machine, and a local df of it
    # would name an unrelated local disk.
    monkeypatch.setattr(leela, "_run", _fake_run({"docker info": (0, str(tmp_path / "in-the-vm"), "")}))
    assert leela.docker_root() is None


def test_check_docker_disk_records_where_docker_is(monkeypatch):
    monkeypatch.setattr(leela, "docker_root", lambda: ("/home/docker-root", "/home"))
    monkeypatch.setattr(leela, "_run", _fake_run({"docker system df": (0, "Images\t215\t88\t113.1GB\t67.18GB (59%)", "")}))
    dd = leela.check_docker_disk()
    assert (dd.root_dir, dd.root_mount) == ("/home/docker-root", "/home")
    assert [r.type for r in dd.rows] == ["Images"]


@pytest.mark.parametrize("df_out", ["Images\t215\t88\t113.1GB\t67.18GB (59%)", ""])
def test_an_unreadable_docker_root_leaves_the_fields_unset_and_the_rows_intact(monkeypatch, df_out):
    monkeypatch.setattr(leela, "docker_root", lambda: None)
    monkeypatch.setattr(leela, "_run", _fake_run({"docker system df": (0, df_out, "")}))
    dd = leela.check_docker_disk()
    assert dd.root_dir is None and dd.root_mount is None
    assert len(dd.rows) == (1 if df_out else 0)
    assert "root_mount" not in dd.model_dump(mode="json")


def test_check_disk_always_reports_the_mounts_it_is_given(monkeypatch):
    monkeypatch.setattr(leela, "_run", _fake_run({"df -h": (0, DF, "")}))
    without = [d.mount for d in leela.check_disk()]
    assert "/srv/docker" not in without
    rows = leela.check_disk(always=["/srv/docker", "/home"])
    mounts = [d.mount for d in rows]
    assert mounts == without + ["/srv/docker"] and len(set(mounts)) == len(mounts)
    assert next(d for d in rows if d.mount == "/srv/docker").alert == "CRITICAL"


def test_run_full_measures_the_mount_docker_is_on(monkeypatch):
    seen = {}
    monkeypatch.setattr(leela, "check_docker_disk", lambda: DockerDisk(rows=[], root_dir="/srv/docker/root",
                                                                       root_mount="/srv/docker"))
    monkeypatch.setattr(leela, "check_disk", lambda always=(): seen.update(always=list(always)) or [])
    monkeypatch.setattr(leela, "check_containers", list)
    monkeypatch.setattr(leela, "check_stack_completeness", list)

    def stop():
        raise _Stop   # only the wiring between the two is under test: stop at the next check

    monkeypatch.setattr(leela, "check_mounts", stop)
    with pytest.raises(_Stop):
        leela.run_full()
    assert seen["always"] == ["/srv/docker"]


class _Stop(Exception):
    pass


# -- saved scans ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_a_scan_saved_before_4_8_1_round_trips_and_keeps_its_id(name):
    """Unchanged since 4.8.1 except what 5.0 meant to change: a cert row loses its pre-1r names (scan_helpers)."""
    saved = without_pre_5_cert_names(GOLDEN[name]["scan"])
    again = MonitorSnapshot.model_validate(GOLDEN[name]["scan"]).model_dump(mode="json")
    assert again == saved
    assert scan_id(again) == scan_id(saved)


def test_the_new_fields_round_trip():
    scan = _scan(home=80, root=12)
    saved = json.loads(scan.model_dump_json())
    assert saved["docker_disk"] == {"rows": [], "root_dir": "/home/docker-root", "root_mount": "/home"}
    assert MonitorSnapshot.model_validate(saved).model_dump(mode="json") == saved


def test_a_mount_the_listing_hides_is_measured_on_its_own(monkeypatch):
    # Docker's root bind-mounted onto /var/lib/docker: plain df lists one entry per device, so only /home shows.
    monkeypatch.setattr(leela, "_run", _fake_run({
        "df -h --output=source,target,pcent /var/lib/docker": (0, "Filesystem Mounted on Use%\n/dev/sdb3 /var/lib/docker 95%", ""),
        "df -h": (0, DF, ""),
    }))
    rows = leela.check_disk(always=["/var/lib/docker"])
    assert [d.mount for d in rows][-1] == "/var/lib/docker"
    assert fw._docker_disk_alert(as_scan(disk=[r.model_dump(mode="json") for r in rows],
                                         docker_disk={"rows": [], "root_mount": "/var/lib/docker"})).used_pct == 95


def test_a_mount_that_cannot_be_measured_is_left_out_and_logged(monkeypatch, caplog):
    monkeypatch.setattr(leela, "_run", _fake_run({
        "df -h --output=source,target,pcent /gone": (1, "", "df: /gone: No such file or directory"),
        "df -h": (0, DF, ""),
    }))
    assert "/gone" not in [d.mount for d in leela.check_disk(always=["/gone"])]
    assert "Could not measure /gone" in caplog.text


def test_a_status_scan_still_measures_dockers_mount(monkeypatch):
    seen = {}
    monkeypatch.setattr(leela, "docker_root", lambda: ("/srv/docker/root", "/srv/docker"))
    monkeypatch.setattr(leela, "check_disk", lambda always=(): seen.update(always=list(always)) or [])
    monkeypatch.setattr(leela, "check_containers", list)
    monkeypatch.setattr(leela, "check_services", dict)
    leela.run_status()
    assert seen["always"] == ["/srv/docker"]


def test_nothing_reclaimable_means_no_prune_even_past_the_always_line(monkeypatch, state):
    # /home full of app data: past 90% the 1 GB minimum is waived, and a prune that frees nothing would run (and announce
    # itself) after every cooldown.
    monkeypatch.setattr(fw, "_has_incomplete_stacks", lambda snap: False)
    monkeypatch.setattr(fw, "_safe_to_prune", lambda snap: True)
    scan = as_scan(disk=[{"mount": "/home", "used_pct": 96}],
                   docker_disk={"rows": [{"type": "Images", "reclaimable": "0B"}, {"type": "Build Cache", "reclaimable": "0B"}],
                                "root_mount": "/home"})
    commands, notifier = _Commands(), FakeNotifier()
    assert not fw.maybe_run_safe_prune(scan, notifier, state, commands)
    assert commands.runs == [] and notifier.notifications == []


def test_the_mount_is_escaped_for_telegram():
    row = DiskRow(mount="/mnt/a&b", used_pct=85)
    assert fw._disk_words(row) == "Docker's disk (/mnt/a&amp;b)"
    assert fw._disk_words(row, telegram=False) == "Docker's disk (/mnt/a&b)"
