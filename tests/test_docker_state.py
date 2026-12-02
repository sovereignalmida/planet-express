"""planet_express/core/docker_state.py: one typed reading, named fields only, partial readings kept and marked."""

import json
import re

from docker_fakes import NS, inspect_line, ps_line

from planet_express.core import docker_state as ds


class FakeRun:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, argv, timeout_s):
        self.calls.append((argv, timeout_s))
        answer = self.answers.pop(0)
        return answer(argv) if callable(answer) else answer


def test_template_reads_named_fields_only():
    """Config.Env holds secrets; Cmd/Entrypoint/Args and the healthcheck's Test can carry them too."""
    for forbidden in ("Env", "Cmd", "Entrypoint", "Args", '"Test"', ".Test", "(index . \"Config\")"):
        assert forbidden not in ds.INSPECT_TEMPLATE
    assert re.findall(r'\{\{json \.Config\}\}|\{\{json \.\}\}', ds.INSPECT_TEMPLATE) == []
    # every optional key is read through index, so a missing one is null and not a template failure
    assert '{{with index .State "Health"}}' in ds.INSPECT_TEMPLATE
    assert '(index . "StartInterval")' in ds.INSPECT_TEMPLATE


def test_parse_a_container_without_a_healthcheck():
    c = ds.parse_container(inspect_line(name="CASA_TRAEFIK", restart_policy="no"))
    assert c.name == "CASA_TRAEFIK" and c.health is None and c.failing_streak is None and c.healthcheck is None
    assert c.restart_policy == "no" and c.exit_code == 0 and c.restart_count == 0


def test_healthcheck_nanoseconds_become_seconds_and_unset_is_none():
    c = ds.parse_container(inspect_line(health="healthy", failing_streak=0,
                                        healthcheck={"interval": 30, "timeout": 5, "start_period": 15, "retries": 3}))
    assert c.healthcheck == ds.Healthcheck(interval_s=30.0, timeout_s=5.0, start_period_s=15.0,
                                           start_interval_s=None, retries=3)
    zero = json.loads(inspect_line())
    zero["healthcheck"] = {"interval": 0, "timeout": None, "start_period": 0, "start_interval": None, "retries": 0}
    assert ds.parse_container(json.dumps(zero)).healthcheck == ds.Healthcheck(None, None, None, None, None)
    assert int(2.5 * NS) == 2_500_000_000


def test_empty_restart_policy_is_no_and_zero_time_is_none():
    c = ds.parse_container(inspect_line(restart_policy="", started_at="0001-01-01T00:00:00Z", status="created"))
    assert c.restart_policy == "no" and c.started_at is None


def test_an_unreadable_restart_policy_is_none_never_no():
    """None can never excuse a stopped container (one_shot.py); "no" could."""
    for value in (None, 0, ["no"]):
        raw = json.loads(inspect_line(restart_policy="no"))
        raw["restart_policy"] = value
        assert ds.parse_container(json.dumps(raw)).restart_policy is None
    raw = json.loads(inspect_line())
    del raw["restart_policy"]
    assert ds.parse_container(json.dumps(raw)).restart_policy is None


def test_only_compose_and_traefik_labels_are_kept():
    c = ds.parse_container(inspect_line(labels={
        "com.docker.compose.project": "media", "traefik.http.routers.x.rule": "Host(`x`)",
        "org.opencontainers.image.source": "https://example.invalid", "SECRET_TOKEN": "hunter2",
    }, service="web", config_files="/s/a.yml,/s/b.yml", one_off="True",
       depends_on="db:service_completed_successfully:false"))
    assert set(c.labels) == {"com.docker.compose.project", "traefik.http.routers.x.rule", "com.docker.compose.service",
                             "com.docker.compose.project.config_files", "com.docker.compose.oneoff",
                             "com.docker.compose.depends_on"}
    assert (c.compose_project, c.compose_service, c.compose_config_files, c.compose_one_off, c.compose_depends_on) == (
        "media", "web", ("/s/a.yml", "/s/b.yml"), True, "db:service_completed_successfully:false")
    bare = ds.parse_container(inspect_line())
    assert (bare.compose_project, bare.compose_config_files, bare.compose_one_off) == ("", (), False)


def test_mounts():
    c = ds.parse_container(inspect_line(mounts=[
        {"Type": "bind", "Source": "/nfs/media", "Destination": "/data", "RW": True},
        {"Type": "volume", "Name": "v", "Source": "/var/lib/docker/volumes/v/_data", "Destination": "/v"}, "junk"]))
    assert c.mounts == (ds.Mount("bind", "/nfs/media", "/data"),
                        ds.Mount("volume", "/var/lib/docker/volumes/v/_data", "/v"))


def test_one_malformed_line_costs_one_container():
    out = "\n".join([inspect_line(name="A"), "template parsing error: boom", inspect_line(name="B", id="b" * 64)])
    run = FakeRun((0, out, ""))
    result = ds.inspect(["A", "X", "B"], run, 7)
    assert [c.name for c in result.containers] == ["A", "B"]
    assert result.malformed == 1 and result.error is None and not result.complete
    assert run.calls == [(["docker", "inspect", "--type", "container", "--format", ds.INSPECT_TEMPLATE, "A", "X", "B"], 7)]


def test_non_zero_exit_keeps_what_docker_printed():
    run = FakeRun((1, inspect_line(name="A") + "\n", "Error: No such object: gone\n"))
    result = ds.inspect(["A", "gone"], run, 7)
    assert [c.name for c in result.containers] == ["A"]
    assert result.error == "Error: No such object: gone" and not result.complete


def test_whole_reading_is_complete():
    result = ds.inspect(["A"], FakeRun((0, inspect_line(name="A"), "")), 7)
    assert result.complete and result.requested == 1


def test_no_refs_calls_nothing():
    run = FakeRun()
    result = ds.inspect([], run, 7)
    assert result.complete and result.containers == () and run.calls == []


def test_refs_go_in_batches_of_fifty():
    refs = [f"c{i}" for i in range(51)]
    run = FakeRun(lambda argv: (0, "\n".join(inspect_line(name=r, id=r) for r in argv[6:]), ""),
                  lambda argv: (0, "\n".join(inspect_line(name=r, id=r) for r in argv[6:]), ""))
    result = ds.inspect(refs, run, 7)
    assert [len(argv) - 6 for argv, _ in run.calls] == [50, 1]
    assert result.complete and len(result.containers) == 51


def test_list_ps_reads_a_name_with_a_quote():
    """Leela built this JSON by string concatenation, so a quote in any value broke the line."""
    run = FakeRun((0, "\n".join([ps_line(name='odd"name'), "not json", ps_line(name="ok", status="Exited (0) 1h ago")]),
                   ""))
    rows = ds.list_ps(run, 5, include_stopped=True)
    assert [(r.name, r.status) for r in rows] == [('odd"name', "Up 2 hours"), ("ok", "Exited (0) 1h ago")]
    assert run.calls == [(["docker", "ps", "-a", "--format", ds.PS_TEMPLATE], 5)]
    assert "--no-trunc" not in run.calls[0][0]     # the short ID is Leela's restart baseline key


def test_list_ps_and_ids_failures_are_none():
    assert ds.list_ps(FakeRun((1, "", "daemon down")), 5, include_stopped=False) is None
    assert ds.list_ids(FakeRun((1, "", "daemon down")), 5, include_stopped=True) is None
    run = FakeRun((0, "aaa\n\nbbb\n", ""))
    assert ds.list_ids(run, 5, include_stopped=False) == ["aaa", "bbb"]
    assert run.calls == [(["docker", "ps", "-q", "--no-trunc"], 5)]


def test_awaited_one_shots_is_per_project():
    from docker_fakes import container
    cs = [container(name="api", project="bondery", service="api",
                    depends_on="migrate:service_completed_successfully:false,db:service_healthy:false"),
          container(name="other", project="else", service="x", depends_on="db:service_completed_successfully:false"),
          container(name="loose")]
    assert ds.awaited_one_shots(cs) == {("bondery", "migrate"), ("else", "db")}


def test_ports_and_restart_max_retries():
    c = ds.parse_container(inspect_line(restart_max_retries=5, ports={
        "80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}, {"HostIp": "::", "HostPort": "8080"}],
        "53/udp": None, "bad": [{"HostIp": "x", "HostPort": "1"}], "9/tcp": [{"HostIp": 1}]}))
    assert c.ports == (ds.Port("80", "tcp", "0.0.0.0", "8080"), ds.Port("80", "tcp", "::", "8080"))
    assert c.restart_max_retries == 5
    assert ds.parse_container(inspect_line(ports=None)).ports == ()
    assert '(index .NetworkSettings "Ports")' in ds.INSPECT_TEMPLATE
