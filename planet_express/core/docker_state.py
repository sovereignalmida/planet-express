"""One typed reading of this host's Docker containers (docs/designs/v4.3-docker-state.md).

Every caller used to write its own `docker inspect --format` template and split the tab-separated result by position, which
grew its own bugs: a trailing empty field lost to strip(), a missing `.State.Health` failing the whole call, `StartInterval`
failing on older Docker. This module reads the facts once, through one template, into a frozen `Container`.

What is read, and what is deliberately not:
  * named fields only. `Config.Env` holds secrets and is never read (as in integrations/ssh_hosts.py, and bender's allowlist
    blocks even `{{json (index . "Config")}}`). Neither are `Cmd`, `Entrypoint`, `Args` or `Healthcheck.Test` (a probe
    command can carry a credential).
  * labels: only `com.docker.compose.*` and `traefik.*` are kept; the rest are dropped while parsing.
  * every optional key goes through `index`, which yields null for a missing key. On current Docker the CLI runs the
    template over the decoded JSON map, where `.State.Health` or `.Config.Healthcheck.StartInterval` on a container without
    one fails the WHOLE template ("map has no entry for key"; verified on Docker 29.10, 2026-12-01).

Each output line is parsed on its own, so a bad line costs one container, not the batch. Docker exits 1 when a requested
container is gone but still prints the others: those are kept, and `InspectResult.complete` says whether the reading is
whole. Each caller decides what an incomplete reading means for it.

No Docker of its own: callers pass a `Runner`, so each keeps its own timeouts, deadlines and error reporting. Nothing here
logs container data.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from planet_express.core.one_shot import awaited_for_completion

log = logging.getLogger("planetexpress.docker_state")

Runner = Callable[[list[str], float], tuple[int, str, str]]   # (argv, timeout_s) -> (returncode, stdout, stderr)

INSPECT_TEMPLATE = (
    '{"id":{{json .Id}},"name":{{json .Name}},"image_id":{{json .Image}},"image":{{json .Config.Image}},'
    '"status":{{json .State.Status}},"exit_code":{{json .State.ExitCode}},"started_at":{{json .State.StartedAt}},'
    '"health":{{with index .State "Health"}}{{json (index . "Status")}}{{else}}null{{end}},'
    '"failing_streak":{{with index .State "Health"}}{{json (index . "FailingStreak")}}{{else}}null{{end}},'
    '"restart_count":{{json .RestartCount}},"restart_policy":{{json .HostConfig.RestartPolicy.Name}},'
    '"network_mode":{{json .HostConfig.NetworkMode}},"labels":{{json .Config.Labels}},'
    '"healthcheck":{{with index .Config "Healthcheck"}}{"interval":{{json (index . "Interval")}},'
    '"timeout":{{json (index . "Timeout")}},"start_period":{{json (index . "StartPeriod")}},'
    '"start_interval":{{json (index . "StartInterval")}},"retries":{{json (index . "Retries")}}}{{else}}null{{end}},'
    '"mounts":{{json .Mounts}},"ports":{{json (index .NetworkSettings "Ports")}},'
    '"restart_max_retries":{{json (index .HostConfig.RestartPolicy "MaximumRetryCount")}}}'
)
# `docker ps` without --no-trunc: the 12-character ID. Leela's restart baseline compares it with the ID it saved in the last
# snapshot, so it must stay the short form.
PS_TEMPLATE = '{"id":{{json .ID}},"name":{{json .Names}},"status":{{json .Status}},"image":{{json .Image}}}'
INSPECT_BATCH = 50
KEPT_LABEL_PREFIXES = ("com.docker.compose.", "traefik.")
_ZERO_TIME = "0001-01-01"
_NANOSECONDS = 1e9


@dataclass(frozen=True)
class Healthcheck:
    interval_s: float | None
    timeout_s: float | None
    start_period_s: float | None
    start_interval_s: float | None
    retries: int | None


@dataclass(frozen=True)
class Mount:
    type: str
    source: str
    destination: str


@dataclass(frozen=True)
class Port:
    container_port: str
    protocol: str
    host_ip: str
    host_port: str


@dataclass(frozen=True)
class Container:
    id: str
    name: str
    image_id: str
    image: str
    status: str
    exit_code: int | None
    started_at: str | None
    health: str | None
    failing_streak: int | None
    restart_count: int | None
    restart_policy: str | None      # None: not read (never a one-shot); Docker's "" (unset) is "no"
    network_mode: str
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    healthcheck: Healthcheck | None = None
    mounts: tuple[Mount, ...] = ()
    ports: tuple[Port, ...] = ()            # published bindings only; an exposed port with no binding has none
    restart_max_retries: int | None = None

    @property
    def compose_project(self) -> str:
        return self.labels.get("com.docker.compose.project", "")

    @property
    def compose_service(self) -> str:
        return self.labels.get("com.docker.compose.service", "")

    @property
    def compose_config_files(self) -> tuple[str, ...]:
        """Compose stores multiple -f inputs as one comma-separated label."""
        value = self.labels.get("com.docker.compose.project.config_files", "")
        return tuple(path for path in value.split(",") if path)

    @property
    def compose_one_off(self) -> bool:
        return self.labels.get("com.docker.compose.oneoff", "").lower() == "true"

    @property
    def compose_depends_on(self) -> str:
        return self.labels.get("com.docker.compose.depends_on", "")


@dataclass(frozen=True)
class PsRow:
    id: str
    name: str
    status: str
    image: str


@dataclass(frozen=True)
class InspectResult:
    containers: tuple[Container, ...]
    requested: int
    malformed: int
    error: str | None

    @property
    def complete(self) -> bool:
        return len(self.containers) == self.requested and self.malformed == 0 and self.error is None


def _str(value) -> str:
    return value if isinstance(value, str) else ""


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _seconds(value) -> float | None:
    """A Docker duration in nanoseconds; unset (null) or 0 is None."""
    number = _int(value)
    return number / _NANOSECONDS if number else None


def _restart_policy(value) -> str | None:
    """Docker reports an unset policy as ""; that is "no". Anything that is not a string was not read, and stays None so
    that it can never excuse a stopped container (planet_express/core/one_shot.py)."""
    if not isinstance(value, str):
        return None
    return value or "no"


def _healthcheck(raw) -> Healthcheck | None:
    if not isinstance(raw, dict):
        return None
    return Healthcheck(
        interval_s=_seconds(raw.get("interval")),
        timeout_s=_seconds(raw.get("timeout")),
        start_period_s=_seconds(raw.get("start_period")),
        start_interval_s=_seconds(raw.get("start_interval")),
        retries=_int(raw.get("retries")) or None,
    )


def _mounts(raw) -> tuple[Mount, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        Mount(type=_str(m.get("Type")), source=_str(m.get("Source")), destination=_str(m.get("Destination")))
        for m in raw if isinstance(m, dict)
    )


def _ports(raw) -> tuple[Port, ...]:
    """NetworkSettings.Ports: {"80/tcp": [{"HostIp", "HostPort"}, ...] or null}. A malformed key or binding is skipped."""
    if not isinstance(raw, dict):
        return ()
    ports = []
    for key, bindings in raw.items():
        number, slash, protocol = key.partition("/") if isinstance(key, str) else ("", "", "")
        if not (number and slash and protocol) or not isinstance(bindings, list):
            continue
        for binding in bindings:
            if isinstance(binding, dict) and isinstance(binding.get("HostIp"), str) \
                    and isinstance(binding.get("HostPort"), str):
                ports.append(Port(number, protocol, binding["HostIp"], binding["HostPort"]))
    return tuple(ports)


def _labels(raw) -> Mapping[str, str]:
    if not isinstance(raw, dict):
        return MappingProxyType({})
    return MappingProxyType({
        key: value for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str) and key.startswith(KEPT_LABEL_PREFIXES)
    })


def parse_container(line: str) -> Container | None:
    """One line of INSPECT_TEMPLATE output, or None if it is not one."""
    try:
        raw = json.loads(line)
    except ValueError:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not isinstance(raw.get("name"), str):
        return None
    started_at = _str(raw.get("started_at"))
    return Container(
        id=raw["id"],
        name=raw["name"].removeprefix("/"),
        image_id=_str(raw.get("image_id")),
        image=_str(raw.get("image")),
        status=_str(raw.get("status")),
        exit_code=_int(raw.get("exit_code")),
        started_at=started_at if started_at and not started_at.startswith(_ZERO_TIME) else None,
        health=raw.get("health") if isinstance(raw.get("health"), str) else None,
        failing_streak=_int(raw.get("failing_streak")),
        restart_count=_int(raw.get("restart_count")),
        restart_policy=_restart_policy(raw.get("restart_policy")),
        network_mode=_str(raw.get("network_mode")),
        labels=_labels(raw.get("labels")),
        healthcheck=_healthcheck(raw.get("healthcheck")),
        mounts=_mounts(raw.get("mounts")),
        ports=_ports(raw.get("ports")),
        restart_max_retries=_int(raw.get("restart_max_retries")),
    )


def _ps_argv(template: str, include_stopped: bool) -> list[str]:
    return ["docker", "ps", *(["-a"] if include_stopped else []), "--format", template]


def list_ids(run: Runner, timeout_s: float, *, include_stopped: bool) -> list[str] | None:
    """Full container IDs, or None when `docker ps` fails."""
    rc, out, err = run(["docker", "ps", *(["-a"] if include_stopped else []), "-q", "--no-trunc"], timeout_s)
    if rc != 0:
        log.warning(f"docker ps failed (exit {rc}): {err.strip()[:300]}")
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def list_ps(run: Runner, timeout_s: float, *, include_stopped: bool) -> list[PsRow] | None:
    """`docker ps` rows (short ID, name, human status, image), or None when it fails. A line that is not a row is skipped."""
    rc, out, err = run(_ps_argv(PS_TEMPLATE, include_stopped), timeout_s)
    if rc != 0:
        log.warning(f"docker ps failed (exit {rc}): {err.strip()[:300]}")
        return None
    rows, skipped = [], 0
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            raw = None
        if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("id", "name", "status", "image")):
            skipped += 1
            continue
        rows.append(PsRow(id=raw["id"], name=raw["name"], status=raw["status"], image=raw["image"]))
    if skipped:
        log.warning(f"docker ps: skipped {skipped} unreadable line(s)")
    return rows


def inspect(refs: Sequence[str], run: Runner, timeout_s: float) -> InspectResult:
    """Inspect `refs` (IDs or names) in batches of INSPECT_BATCH; `timeout_s` applies to each call."""
    refs = list(refs)
    containers: list[Container] = []
    malformed = 0
    errors: list[str] = []
    for start in range(0, len(refs), INSPECT_BATCH):
        batch = refs[start:start + INSPECT_BATCH]
        # --type container: a name whose container vanished must not resolve to an image, network or volume of the
        # same name (the template would fail on it and take the batch's exit status with it).
        rc, out, err = run(["docker", "inspect", "--type", "container", "--format", INSPECT_TEMPLATE, *batch], timeout_s)
        if rc != 0:
            errors.append(err.strip() or f"exit {rc}")
        for line in out.splitlines():
            if not line.strip():
                continue
            container = parse_container(line)
            if container is None:
                malformed += 1
            else:
                containers.append(container)
    return InspectResult(
        containers=tuple(containers), requested=len(refs), malformed=malformed,
        error="; ".join(errors) if errors else None,
    )


def awaited_one_shots(containers: Iterable[Container]) -> set[tuple[str, str]]:
    """(project, service) pairs that some container in the same Compose project waits on with
    service_completed_successfully (planet_express/core/one_shot.py)."""
    by_project: dict[str, list[str]] = {}
    for container in containers:
        if container.compose_project:
            by_project.setdefault(container.compose_project, []).append(container.compose_depends_on)
    return {(project, service) for project, labels in by_project.items()
            for service in awaited_for_completion(labels)}
