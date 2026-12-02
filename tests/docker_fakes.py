"""Docker output as planet_express/core/docker_state.py's templates produce it, for fakes. No test talks to a daemon."""

import json

from planet_express.core.docker_state import Container, parse_container

NS = 1_000_000_000


def inspect_line(
    *, name="CASA_TEST", id="a" * 64, status="running", exit_code=0, restart_policy="unless-stopped",
    restart_count=0, started_at="2026-11-30T10:00:00Z", health=None, failing_streak=None, network_mode="default",
    labels=None, healthcheck=None, mounts=None, image="img:latest", image_id="sha256:" + "f" * 64,
    project=None, service=None, config_files=None, one_off=None, depends_on=None, ports=None, restart_max_retries=0,
) -> str:
    """One line of INSPECT_TEMPLATE output. `project`/`service`/`config_files`/`one_off`/`depends_on` are shorthands for the
    com.docker.compose.* labels; `healthcheck` takes seconds (or None for no healthcheck) and is written in nanoseconds,
    with unset keys as null, as Docker does."""
    labels = dict(labels or {})
    for key, value in (("project", project), ("service", service), ("project.config_files", config_files),
                       ("oneoff", one_off), ("depends_on", depends_on)):
        if value is not None:
            labels[f"com.docker.compose.{key}"] = value
    hc = None
    if healthcheck is not None:
        hc = {key: (None if healthcheck.get(key) is None else
                    healthcheck[key] if key == "retries" else int(healthcheck[key] * NS))
              for key in ("interval", "timeout", "start_period", "start_interval", "retries")}
    return json.dumps({
        "id": id, "name": "/" + name, "image_id": image_id, "image": image, "status": status, "exit_code": exit_code,
        "started_at": started_at, "health": health, "failing_streak": failing_streak, "restart_count": restart_count,
        "restart_policy": restart_policy, "network_mode": network_mode, "labels": labels or None,
        "healthcheck": hc, "mounts": mounts or [], "ports": ports, "restart_max_retries": restart_max_retries,
    })


def ps_line(*, name="CASA_TEST", id="abc123def456", status="Up 2 hours", image="img:latest") -> str:
    """One line of PS_TEMPLATE output."""
    return json.dumps({"id": id, "name": name, "status": status, "image": image})


def container(**fields) -> Container:
    """A Container exactly as parsing inspect_line(**fields) would give it."""
    parsed = parse_container(inspect_line(**fields))
    assert parsed is not None
    return parsed
